"""Replay synthetic changeovers over Modbus TCP, one fresh reading per second."""

import argparse
import asyncio
import json
from collections import defaultdict
from pathlib import Path

from pymodbus.datastore import (
    ModbusDeviceContext,
    ModbusSequentialDataBlock,
    ModbusServerContext,
)
from pymodbus.server import StartAsyncTcpServer

from registers import (
    BIND_HOST,
    DEVICE_ID,
    PORT,
    READING_FIELDS,
    SENSOR_ADDRESS,
    SENSOR_FIELDS,
    encode_sample,
)

DATA_PATH = Path(__file__).parent / "data" / "changeovers.jsonl"
READY_THRESHOLD = 99.5


def load_runs(split: str, run_ids: list[str] | None) -> list[tuple[str, list[dict]]]:
    """Return (run_id, rows sorted by time) for the selected runs, in file order."""
    runs = defaultdict(list)
    with DATA_PATH.open() as file:
        for line in file:
            row = json.loads(line)
            if run_ids and row["run_id"] not in run_ids:
                continue
            if not run_ids and split != "all" and row["split"] != split:
                continue
            runs[row["run_id"]].append(row)
    missing = set(run_ids or []) - runs.keys()
    if missing:
        raise SystemExit(f"Unknown run IDs: {', '.join(sorted(missing))}")
    if not runs:
        raise SystemExit(f"No runs found for split {split!r}")
    return [(run_id, sorted(rows, key=lambda r: r["elapsed_s"])) for run_id, rows in runs.items()]


def create_device() -> ModbusDeviceContext:
    # PyModbus maps wire address 0 to datastore address 1.
    return ModbusDeviceContext(
        ir=ModbusSequentialDataBlock(SENSOR_ADDRESS + 1, [0] * len(SENSOR_FIELDS)),
        hr=ModbusSequentialDataBlock(1, [0, 1, 2]),
    )


def publish_sample(device: ModbusDeviceContext, row: dict, sample_id: int, changeover_id: int):
    sample = {
        "sample_id": sample_id,
        "changeover_id": changeover_id,
        **{field: row[field] for field in READING_FIELDS},
    }
    # Publish all eight registers together so a poller sees a complete sample.
    device.setValues(4, SENSOR_ADDRESS, encode_sample(sample))


async def replay(
    device: ModbusDeviceContext,
    runs: list[tuple[str, list[dict]]],
    interval: float,
    freeze_at: int | None,
    freeze_seconds: float,
) -> None:
    sample_id = 0
    changeover_id = 0

    while True:  # loop over the selected runs until stopped
        for run_id, rows in runs:
            changeover_id = (changeover_id + 1) % 65536
            ready_at = next(
                (r["elapsed_s"] for r in rows if r["beer_fraction_pct"] >= READY_THRESHOLD), None
            )
            print(
                f"changeover {changeover_id}: {run_id}, {len(rows)} readings, "
                f"truly ready at {ready_at} s",
                flush=True,
            )
            for row in rows:
                sample_id = (sample_id + 1) % 65536  # Wrap at the 16-bit register limit.
                publish_sample(device, row, sample_id, changeover_id)

                if sample_id == freeze_at:
                    # The server keeps answering reads, but the values stop changing.
                    print(f"freezing at sample {sample_id} for {freeze_seconds} s", flush=True)
                    await asyncio.sleep(freeze_seconds)
                    freeze_at = None
                await asyncio.sleep(interval)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("train", "validation", "test", "all"), default="test")
    parser.add_argument("--run", action="append", dest="run_ids", metavar="RUN_ID",
                        help="replay only this run; repeat to choose several")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="seconds between fresh readings")
    parser.add_argument("--freeze-at", type=int, metavar="SAMPLE_ID",
                        help="stop updating after this sample ID, once")
    parser.add_argument("--freeze-seconds", type=float, default=5.0)
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval must be positive")

    runs = load_runs(args.split, args.run_ids)
    device = create_device()
    context = ModbusServerContext(devices={DEVICE_ID: device}, single=False)
    print(f"serving {len(runs)} runs on {BIND_HOST}:{PORT}", flush=True)
    await asyncio.gather(
        StartAsyncTcpServer(context=context, address=(BIND_HOST, PORT)),
        replay(device, runs, args.interval, args.freeze_at, args.freeze_seconds),
    )


if __name__ == "__main__":
    asyncio.run(main())
