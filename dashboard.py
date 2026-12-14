"""Serve the Linewatch demo from this machine. Run with python dashboard.py."""

import argparse
import asyncio
import json
import math
import os
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import onnxruntime as ort
from aiohttp import WSMsgType, web
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.datastore import ModbusServerContext
from pymodbus.exceptions import ModbusException
from pymodbus.server import ModbusTcpServer

from poll import STALE_SECONDS
from registers import DEVICE_ID, HOST, PORT, READING_FIELDS, SENSOR_ADDRESS, SENSOR_FIELDS, decode_sample
from simulator import create_device, load_runs, publish_sample

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
MODELS = ROOT / "models"
CONTRACT = json.loads((MODELS / "linewatch_cnn.json").read_text())
WINDOW = CONTRACT["input_shape"][-1]
MODEL_FILES = {
    "fp32": CONTRACT["model_file"],
    "dynamic": "linewatch_cnn_int8_dynamic.onnx",
    "static": "linewatch_cnn_int8_static.onnx",
}
# Limits for a public host: each live viewer gets its own simulator.
MAX_LIVE = int(os.environ.get("LINEWATCH_MAX_LIVE", "20"))
LIVE_LIMIT_S = int(os.environ.get("LINEWATCH_LIVE_LIMIT_S", "900"))


class Inference:
    def __init__(self):
        if tuple(CONTRACT["sensor_order"]) != READING_FIELDS:
            raise ValueError("Model sensor order differs from the Modbus register layout")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.sessions = {
            key: ort.InferenceSession(str(MODELS / file), options, providers=["CPUExecutionProvider"])
            for key, file in MODEL_FILES.items()
        }

    def predict(self, window):
        if len(window) < WINDOW:
            return None
        readings = np.asarray(window, dtype=np.float32).T[None, :, :]
        scores = {}
        for name, session in self.sessions.items():
            result = session.run([CONTRACT["output_name"]], {CONTRACT["input_name"]: readings})
            score = float(result[0][0])
            if not math.isfinite(score):
                raise ValueError("Invalid model output")
            scores[name] = score
        return scores


def scored_frame(sample, reference, window, inference):
    sensors = [sample[field] for field in READING_FIELDS]
    window.append(sensors)
    return {
        "values": sensors,
        "actual": reference["beer_fraction_pct"] if reference else None,
        "scores": inference.predict(window),
    }


def make_catalog(runs, inference, external):
    """Score one window at a time, matching inference on the live sensor feed."""
    recordings = {}
    catalog = []
    for run_id, rows in runs.items():
        window = deque(maxlen=WINDOW)
        frames = [scored_frame(row, row, window, inference) for row in rows]
        recordings[run_id] = frames
        catalog.append({"id": run_id, "style": rows[0]["beer_style"], "length": len(frames)})

    frames = [frame for run in recordings.values() for frame in run]
    ready = np.array([f["actual"] >= CONTRACT["ready_threshold_pct"] for f in frames])
    decisions = {"blue": np.array([f["values"][2] <= 8 for f in frames])}
    for name in MODEL_FILES:
        decisions[name] = np.array([
            f["scores"] is not None and f["scores"][name] >= CONTRACT["switch_cutoff_pct"]
            for f in frames
        ])

    results = {}
    for name, switch in decisions.items():
        results[name] = {
            "detected": int((switch & ready).sum()),
            "false": int((switch & ~ready).sum()),
            "kb": (MODELS / MODEL_FILES[name]).stat().st_size / 1024 if name in MODEL_FILES else None,
        }
    return recordings, {
        "runs": catalog,
        "results": results,
        "total": len(frames),
        "ready": int(ready.sum()),
        "window": WINDOW,
        "threshold": CONTRACT["ready_threshold_pct"],
        "cutoff": CONTRACT["switch_cutoff_pct"],
        "stale": STALE_SECONDS,
        "external": external,
    }


class LiveFeed:
    """One viewer's loopback simulator or a read-only connection to simulator.py."""

    def __init__(self, rows, inference, external):
        self.rows = rows
        self.inference = inference
        self.external = external
        self.server = None
        self.client = None
        self.publisher = None
        self.updates_enabled = asyncio.Event()
        self.port = PORT
        self.playing = False
        self.frozen = False
        self.position = 0
        self.window = deque(maxlen=WINDOW)
        self.last_id = None
        self.last_changeover = None
        self.last_fresh = None
        self.stale = False

    async def publish(self):
        # The 1 Hz publisher runs independently of browser messages and Modbus reads.
        for index in range(1, len(self.rows)):
            while True:
                await self.updates_enabled.wait()
                await asyncio.sleep(CONTRACT["sample_interval_s"])
                if self.updates_enabled.is_set():
                    break
            publish_sample(self.device, self.rows[index], index + 1, 1)

    async def connect(self):
        if not self.external:
            self.device = create_device()
            context = ModbusServerContext(devices={DEVICE_ID: self.device}, single=False)
            # Isolate each browser's controls from other viewers and the CLI simulator.
            self.server = ModbusTcpServer(context, address=(HOST, 0))
            await self.server.serve_forever(background=True)
            self.port = self.server.transport.sockets[0].getsockname()[1]
            publish_sample(self.device, self.rows[0], 1, 1)
            self.publisher = asyncio.create_task(self.publish())
        self.client = AsyncModbusTcpClient(HOST, port=self.port, timeout=1, retries=0, reconnect_delay=0)
        if not await self.client.connect():
            raise ConnectionError("Modbus simulator unavailable")

    def control(self, action):
        if action == "start":
            self.playing = True
            if self.last_id is not None:
                self.last_fresh = time.monotonic()
        elif action == "pause":
            self.playing = False
            self.frozen = False
        elif action == "freeze" and self.playing and not self.external:
            self.frozen = not self.frozen
        if self.playing and not self.frozen:
            self.updates_enabled.set()
        else:
            self.updates_enabled.clear()

    async def poll(self):
        response = await self.client.read_input_registers(
            SENSOR_ADDRESS, count=len(SENSOR_FIELDS), device_id=DEVICE_ID
        )
        if response.isError():
            raise ConnectionError("Modbus register read failed")
        sample = decode_sample(response.registers)
        now = time.monotonic()
        sample_id = sample["sample_id"]
        changeover = sample["changeover_id"]
        new_run = changeover != self.last_changeover
        frame = None
        if sample_id != self.last_id or new_run:
            if new_run or sample_id != (self.last_id + 1) % 65536:
                self.window.clear()
            if self.external:
                self.position = 0 if new_run else self.position + 1
            else:
                self.position = sample_id - 1
            reference = None if self.external else self.rows[self.position]
            frame = scored_frame(sample, reference, self.window, self.inference)
            self.last_id = sample_id
            self.last_changeover = changeover
            self.last_fresh = now
            self.stale = False
        elif now - self.last_fresh >= STALE_SECONDS:
            self.window.clear()
            self.stale = True

        if not self.external and self.position == len(self.rows) - 1:
            self.playing = False
        return {
            "frame": frame, "sample": sample_id, "changeover": changeover, "port": self.port,
            "position": self.position, "playing": self.playing, "frozen": self.frozen,
            "stale": self.stale, "freshCount": len(self.window), "newRun": new_run,
        }

    async def stream(self, ws):
        await self.connect()
        # The initial sample is available even before the first press of Play.
        await ws.send_json(await self.poll())
        while not ws.closed:
            try:
                message = await ws.receive(timeout=0.25 if self.playing else None)
            except asyncio.TimeoutError:
                await ws.send_json(await self.poll())
                continue
            if message.type != WSMsgType.TEXT:
                break
            self.control(message.data)
            if self.playing:
                await ws.send_json(await self.poll())
            else:
                await ws.send_json({"playing": False, "frozen": False})

    async def close(self):
        if self.publisher:
            self.publisher.cancel()
            await asyncio.gather(self.publisher, return_exceptions=True)
        if self.client:
            self.client.close()
        if self.server:
            await self.server.shutdown()


def make_app(external=False):
    app = web.Application()
    runs = dict(load_runs("test", None))
    inference = Inference()
    recordings, catalog = make_catalog(runs, inference, external)
    active = 0

    async def index(request):
        return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    async def overview(request):
        return web.json_response(catalog)

    async def replay(request):
        key = request.match_info["run"]
        if key not in recordings:
            raise web.HTTPNotFound()
        return web.json_response(recordings[key])

    async def live(request):
        if urlsplit(request.headers.get("Origin", "")).netloc != request.host:
            raise web.HTTPForbidden()
        key = request.match_info["run"]
        if key not in runs:
            raise web.HTTPNotFound()
        nonlocal active
        ws = web.WebSocketResponse(heartbeat=15, max_msg_size=256)
        await ws.prepare(request)
        if active >= MAX_LIVE:
            await ws.send_json({"error": "The live demo is full right now. Choose Replay or try again in a few minutes."})
            await ws.close()
            return ws
        active += 1
        feed = LiveFeed(runs[key], inference, external)
        try:
            async with asyncio.timeout(LIVE_LIMIT_S):
                await feed.stream(ws)
        except TimeoutError:
            if not ws.closed:
                await ws.send_json({"error": f"Live session ended after {LIVE_LIMIT_S // 60} minutes. Reconnect to keep watching."})
        except (OSError, ModbusException, ValueError, RuntimeError):
            if not ws.closed:
                await ws.send_json({"error": "Modbus connection lost. Check the simulator and reconnect."})
        finally:
            active -= 1
            await feed.close()
        return ws

    app.router.add_get("/", index)
    app.router.add_get("/api/catalog", overview)
    app.router.add_get("/api/replay/{run}", replay)
    app.router.add_get("/api/live/{run}", live)
    app.router.add_static("/web", WEB)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=HOST, help="Address to serve the UI on (0.0.0.0 in a container)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    parser.add_argument("--external", action="store_true",
                        help="Read live data from a separately running simulator.py on port 15020")
    args = parser.parse_args()
    web.run_app(make_app(args.external), host=args.host, port=args.port)
