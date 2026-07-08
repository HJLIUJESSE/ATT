import argparse
import os
import time
from datetime import datetime

import pyvisa


VISA_ADDRESS = "USB0::0x0957::0x3718::MY49A00704::0::INSTR"
FIXED_ATTENUATION_DB = 1.0
MONITOR_INTERVAL_SEC = 1.0
SWEEP_DWELL_SEC = 3.0
LOW_POWER_THRESHOLD_DBM = -50.0
WAVELENGTH_NM = 1550
ATTENUATION_SPEED_DB_PER_SEC = 1000
PORT_PAIR_TO_SCPI_PORT = {
    "1-2": 1,
    "3-4": 3,
    "5-6": 5,
    "7-8": 7,
}


def query_float(inst, command: str) -> float:
    return float(inst.query(command).strip())


def normalize_port_pair(port_pair: str) -> str:
    cleaned = port_pair.strip().replace(" ", "")
    if len(cleaned) == 2 and cleaned.isdigit():
        cleaned = f"{cleaned[0]}-{cleaned[1]}"
    if cleaned not in PORT_PAIR_TO_SCPI_PORT:
        valid_pairs = ", ".join(PORT_PAIR_TO_SCPI_PORT)
        raise ValueError(f"Port pair must be one of: {valid_pairs}.")
    return cleaned


def scpi_port_from_port_pair(port_pair: str) -> int:
    return PORT_PAIR_TO_SCPI_PORT[normalize_port_pair(port_pair)]


def port_pair_from_scpi_port(scpi_port: int) -> str:
    for port_pair, mapped_port in PORT_PAIR_TO_SCPI_PORT.items():
        if mapped_port == scpi_port:
            return port_pair
    raise ValueError("N7764A SCPI port must be one of 1, 3, 5, or 7.")


def check_instrument_error(inst) -> None:
    err = inst.query("SYST:ERR?").strip()
    if not err.startswith("+0"):
        raise RuntimeError(f"Instrument error: {err}")


def set_attenuation(inst, scpi_port: int, attenuation_db: float) -> None:
    inst.write(f"INP{scpi_port}:ATT {attenuation_db}")
    inst.query("*OPC?")
    check_instrument_error(inst)


def configure_fixed_attenuation(inst, scpi_port: int, attenuation_db: float) -> None:
    inst.write("*CLS")
    inst.write(f"OUTP{scpi_port}:APM 0")
    inst.write(f"OUTP{scpi_port}:POW:CONTR 0")
    inst.write(f"INP{scpi_port}:OFFS 0")
    inst.write(f"OUTP{scpi_port}:POW:OFFS 0")
    inst.write(f"INP{scpi_port}:WAV {WAVELENGTH_NM}NM")
    inst.write(f"INP{scpi_port}:ATT:SPE {ATTENUATION_SPEED_DB_PER_SEC}")
    set_attenuation(inst, scpi_port, attenuation_db)
    inst.write(f"OUTP{scpi_port}:STAT ON")
    inst.query("*OPC?")
    time.sleep(1.0)
    check_instrument_error(inst)


def read_channel_state(inst, scpi_port: int) -> tuple[float, str, float]:
    attenuation_db = query_float(inst, f"INP{scpi_port}:ATT?")
    output_state = inst.query(f"OUTP{scpi_port}:STAT?").strip()
    measured_power_dbm = query_float(inst, f"READ{scpi_port}:POW?")
    check_instrument_error(inst)
    return attenuation_db, output_state, measured_power_dbm


def print_channel_setup(inst, scpi_port: int) -> None:
    apm = inst.query(f"OUTP{scpi_port}:APM?").strip()
    power_control = inst.query(f"OUTP{scpi_port}:POW:CONTR?").strip()
    input_offset = query_float(inst, f"INP{scpi_port}:OFFS?")
    output_power_offset = query_float(inst, f"OUTP{scpi_port}:POW:OFFS?")
    wavelength_nm = query_float(inst, f"INP{scpi_port}:WAV?") * 1e9
    attenuation_speed = query_float(inst, f"INP{scpi_port}:ATT:SPE?")
    check_instrument_error(inst)

    port_pair = port_pair_from_scpi_port(scpi_port)
    print(
        f"Ports {port_pair} setup (SCPI port {scpi_port}): "
        f"APM={apm}, POW_CTRL={power_control}, "
        f"IN_OFFSET={input_offset:.3f} dB, "
        f"OUT_POWER_OFFSET={output_power_offset:.3f} dB, "
        f"WAVELENGTH={wavelength_nm:.1f} nm, "
        f"ATT_SPEED={attenuation_speed:.1f} dB/s"
    )


def monitor_channel_output(
    visa_address: str,
    scpi_port: int,
    attenuation_db: float,
    interval_sec: float,
    sample_limit: int | None = None,
) -> None:
    port_pair = port_pair_from_scpi_port(scpi_port)

    rm = pyvisa.ResourceManager()
    inst = None
    baseline_power_dbm = None

    try:
        inst = rm.open_resource(visa_address)
        inst.timeout = 5000

        idn = inst.query("*IDN?").strip()
        print(f"Connected to: {idn}")
        configure_fixed_attenuation(inst, scpi_port, attenuation_db)
        print_channel_setup(inst, scpi_port)

        print(
            f"Monitoring ports {port_pair} (SCPI INP/OUTP/READ{scpi_port}): "
            f"target attenuation={attenuation_db:.2f} dB, "
            f"interval={interval_sec:.1f}s"
        )
        print("Press Ctrl+C to stop.")

        sample_count = 0
        while sample_limit is None or sample_count < sample_limit:
            actual_att_db, output_state, measured_power_dbm = read_channel_state(
                inst,
                scpi_port,
            )

            attenuation_was_reapplied = False
            if abs(actual_att_db - attenuation_db) > 0.05:
                set_attenuation(inst, scpi_port, attenuation_db)
                time.sleep(0.2)
                actual_att_db, output_state, measured_power_dbm = read_channel_state(
                    inst,
                    scpi_port,
                )
                attenuation_was_reapplied = True

            if baseline_power_dbm is None and measured_power_dbm > LOW_POWER_THRESHOLD_DBM:
                baseline_power_dbm = measured_power_dbm

            if output_state != "1":
                status = "OUTPUT_OFF"
            elif measured_power_dbm <= LOW_POWER_THRESHOLD_DBM:
                status = "LOW_OR_NO_LIGHT"
            elif attenuation_was_reapplied:
                status = "ATT_REAPPLIED"
            elif abs(actual_att_db - attenuation_db) > 0.05:
                status = "ATT_CHANGED"
            else:
                status = "OK"

            if baseline_power_dbm is None:
                delta_text = "n/a"
            else:
                delta_text = f"{measured_power_dbm - baseline_power_dbm:+.2f} dB"

            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(
                f"{timestamp} | ports {port_pair} | "
                f"ATT={actual_att_db:.3f} dB | "
                f"OUT={output_state} | "
                f"POWER={measured_power_dbm:.3f} dBm | "
                f"DELTA={delta_text} | "
                f"{status}",
                flush=True,
            )

            sample_count += 1
            time.sleep(interval_sec)

    except KeyboardInterrupt:
        print("Monitoring stopped.")
    except pyvisa.VisaIOError as exc:
        raise RuntimeError(f"VISA communication failed: {exc}") from exc
    finally:
        if inst is not None:
            inst.close()
        rm.close()


def sweep_channel_attenuation(
    visa_address: str,
    scpi_port: int,
    attenuation_values_db: list[float],
    dwell_sec: float,
) -> None:
    if not attenuation_values_db:
        raise ValueError("Sweep must include at least one attenuation value.")
    port_pair = port_pair_from_scpi_port(scpi_port)

    rm = pyvisa.ResourceManager()
    inst = None

    try:
        inst = rm.open_resource(visa_address)
        inst.timeout = 5000

        idn = inst.query("*IDN?").strip()
        print(f"Connected to: {idn}")
        configure_fixed_attenuation(inst, scpi_port, attenuation_values_db[0])
        print_channel_setup(inst, scpi_port)

        print(
            f"Sweeping ports {port_pair} (SCPI INP/OUTP/READ{scpi_port}): "
            f"values={attenuation_values_db}, "
            f"dwell={dwell_sec:.1f}s"
        )
        print("Watch the external PD. Press Ctrl+C to stop.")

        while True:
            for target_att_db in attenuation_values_db:
                set_attenuation(inst, scpi_port, target_att_db)
                inst.write(f"OUTP{scpi_port}:STAT ON")
                inst.query("*OPC?")
                time.sleep(0.5)

                actual_att_db, output_state, measured_power_dbm = read_channel_state(
                    inst,
                    scpi_port,
                )
                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                print(
                    f"{timestamp} | ports {port_pair} | "
                    f"TARGET_ATT={target_att_db:.3f} dB | "
                    f"READBACK_ATT={actual_att_db:.3f} dB | "
                    f"OUT={output_state} | "
                    f"N7764A_POWER={measured_power_dbm:.3f} dBm",
                    flush=True,
                )
                time.sleep(dwell_sec)

    except KeyboardInterrupt:
        print("Sweep stopped.")
    except pyvisa.VisaIOError as exc:
        raise RuntimeError(f"VISA communication failed: {exc}") from exc
    finally:
        if inst is not None:
            inst.close()
        rm.close()


def get_sample_limit() -> int | None:
    value = os.environ.get("MONITOR_SAMPLE_LIMIT")
    if not value:
        return None
    return int(value)


def parse_sweep_values(value: str) -> list[float]:
    return [float(item.strip()) for item in value.split(",") if item.strip()]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Configure and monitor Keysight N7764A attenuation.",
    )
    parser.add_argument(
        "--ports",
        type=normalize_port_pair,
        required=True,
        help="Optical port pair to control: 1-2, 3-4, 5-6, or 7-8.",
    )
    parser.add_argument(
        "--attenuation",
        type=float,
        default=FIXED_ATTENUATION_DB,
        help="Fixed attenuation in dB for monitor mode.",
    )
    parser.add_argument(
        "--sweep",
        type=parse_sweep_values,
        help="Comma-separated attenuation sweep values, for example: 1,3,6,10,15",
    )
    parser.add_argument(
        "--dwell",
        type=float,
        default=SWEEP_DWELL_SEC,
        help="Seconds to hold each attenuation value in sweep mode.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=MONITOR_INTERVAL_SEC,
        help="Seconds between monitor samples.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    scpi_port = scpi_port_from_port_pair(args.ports)
    if args.sweep:
        sweep_channel_attenuation(
            VISA_ADDRESS,
            scpi_port=scpi_port,
            attenuation_values_db=args.sweep,
            dwell_sec=args.dwell,
        )
    else:
        monitor_channel_output(
            VISA_ADDRESS,
            scpi_port=scpi_port,
            attenuation_db=args.attenuation,
            interval_sec=args.interval,
            sample_limit=get_sample_limit(),
        )
