"""Poll the simulator and print each sensor sample as JSON."""

import argparse
import json
import time

from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

from registers import DEVICE_ID, HOST, PORT, SENSOR_ADDRESS, SENSOR_FIELDS, decode_sample

STALE_SECONDS = 2.5


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=5)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be at least 1")

    client = ModbusTcpClient(HOST, port=PORT, timeout=2, retries=0)
    try:
        if not client.connect():
            raise SystemExit(f"Could not connect to the simulator at {HOST}:{PORT}.")
        last_id = None
        for index in range(args.samples):
            if index:
                time.sleep(0.25)
            response = client.read_input_registers(
                SENSOR_ADDRESS, count=len(SENSOR_FIELDS), device_id=DEVICE_ID
            )
            if response.isError():
                raise SystemExit(f"Simulator rejected the register read: {response}")
            sample = decode_sample(response.registers)

            sample_id = sample["sample_id"]
            now = time.monotonic()

            if sample_id != last_id:
                last_id = sample_id
                last_id_time = now 

            is_stale = now - last_id_time >= STALE_SECONDS
            sample["is_stale"] = is_stale
        
            print(json.dumps(sample,), flush=True)
    except ModbusException as error:
        raise SystemExit(f"Modbus read failed: {error}") from error
    finally:
        client.close()


if __name__ == "__main__":
    main()
