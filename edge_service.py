"""Poll the sensor, keep a 10-second window per changeover, and predict beer %."""

import json
import logging
import math
import os
import time
from collections import deque
from pathlib import Path

import numpy as np
import onnxruntime as ort
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException

from registers import DEVICE_ID, HOST, PORT, READING_FIELDS, SENSOR_ADDRESS, SENSOR_FIELDS, decode_sample

# The service logs connection loss itself (modbus_lost / modbus_restored), once per change.
logging.getLogger("pymodbus").setLevel(logging.CRITICAL)

MODELS = Path(__file__).parent / "models"
POLL_SECONDS = 0.25
STALE_SECONDS = 2.5
# Prometheus scrapes http://METRICS_HOST:METRICS_PORT/metrics. Docker sets the host to 0.0.0.0.
METRICS_HOST = os.environ.get("LINEWATCH_METRICS_HOST", "127.0.0.1")
METRICS_PORT = int(os.environ.get("LINEWATCH_METRICS_PORT", "9108"))

# Prometheus metrics. Gauges hold the latest value; counters only go up.
POLLS = Counter("linewatch_polls", "Modbus register reads", ["result"])
FRESH_READINGS = Counter("linewatch_fresh_readings", "New sensor readings (new sample_id)")
STALE_EVENTS = Counter("linewatch_stale_events", "Times the sensor data went stale")
STALE = Gauge("linewatch_stale", "1 while sensor data is stale")
SECONDS_SINCE_FRESH = Gauge("linewatch_seconds_since_fresh_reading", "Age of the newest fresh reading")
WINDOW_READINGS = Gauge("linewatch_window_readings", "Fresh readings in the model window")
CHANGEOVER_ID = Gauge("linewatch_changeover_id", "Current changeover ID from the sensor")
SENSOR_READING = Gauge("linewatch_sensor_reading", "Latest fresh sensor reading", ["sensor"])
PREDICTED_PCT = Gauge("linewatch_predicted_beer_pct", "Predicted beer fraction (NaN until the window is full)")
RECOMMENDS_SWITCH = Gauge("linewatch_recommends_switch", "1 when the prediction is at or above the cutoff")
SWITCH_CUTOFF = Gauge("linewatch_switch_cutoff_pct", "Switch cutoff from the model contract")
MODEL_INFO = Gauge("linewatch_model_info", "Model in use (value is always 1)", ["model_file", "precision"])
INFERENCE_SECONDS = Histogram(
    "linewatch_inference_seconds", "Time for one model run",
    buckets=(2.5e-5, 5e-5, 1e-4, 2.5e-4, 5e-4, 1e-3, 2.5e-3, 1e-2),
)


def load_model():
    """Read the contract, check it matches the register layout, open the ONNX session."""
    contract = json.loads((MODELS / "linewatch_cnn.json").read_text())
    if tuple(contract["sensor_order"]) != READING_FIELDS:
        raise ValueError(
            f"Model expects sensors in order {contract['sensor_order']}, "
            f"but the registers provide {list(READING_FIELDS)}"
        )

    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    session = ort.InferenceSession(
        str(MODELS / contract["model_file"]), options, providers=["CPUExecutionProvider"]
    )

    # Fail at startup if the model file doesn't match what the contract promises.
    model_input = session.get_inputs()[0]
    if model_input.name != contract["input_name"]:
        raise ValueError(
            f"Model input is named {model_input.name!r}, contract says {contract['input_name']!r}"
        )
    # Compare sensors x seconds only; the batch dimension is just a label.
    if model_input.shape[1:] != contract["input_shape"][1:]:
        raise ValueError(
            f"Model input shape is {model_input.shape}, contract says {contract['input_shape']}"
        )
    onnx_types = {"float32": "tensor(float)"}  # numpy name -> ONNX Runtime name
    if model_input.type != onnx_types.get(contract["input_dtype"]):
        raise ValueError(
            f"Model input type is {model_input.type}, contract says {contract['input_dtype']}"
        )

    # Warm-up: the first run sets up memory; also proves the model runs on this machine.
    n_sensors, n_seconds = contract["input_shape"][1:]
    session.run(None, {contract["input_name"]: np.zeros((1, n_sensors, n_seconds), dtype=np.float32)})
    return contract, session


def predict(session, contract, window):
    """window: deque of the last 10 readings (each a list of 6). Return predicted beer %."""
    x = np.array(window, dtype=np.float32)
    x = x.T
    x = x[None, :, :]
    predictions = session.run(None, {contract["input_name"]: x})
    return float(predictions[0][0])


def read_sample(client):
    """Return the decoded sensor sample, or None if the read failed."""
    try:
        response = client.read_input_registers(
            SENSOR_ADDRESS, count=len(SENSOR_FIELDS), device_id=DEVICE_ID
        )
    except ModbusException:
        return None
    if response.isError():
        return None
    return decode_sample(response.registers)


def log(**fields):
    print(json.dumps(fields), flush=True)


def main():
    contract, session = load_model()
    cutoff = contract["switch_cutoff_pct"]
    window = deque(maxlen=contract["input_shape"][-1])  # the last 10 fresh readings

    last_id = None
    last_changeover = None
    last_fresh = time.monotonic()
    stale = False
    connected = True

    start_http_server(METRICS_PORT, addr=METRICS_HOST)
    SWITCH_CUTOFF.set(cutoff)
    precision = "int8" if "int8" in contract["model_file"] else "fp32"
    MODEL_INFO.labels(model_file=contract["model_file"], precision=precision).set(1)
    PREDICTED_PCT.set(math.nan)

    client = ModbusTcpClient(HOST, port=PORT, timeout=2, retries=0)
    try:
        if not client.connect():
            raise SystemExit(f"Could not connect to the simulator at {HOST}:{PORT}.")
        log(event="started", model=contract["model_file"], cutoff_pct=round(cutoff, 2),
            metrics=f"http://{METRICS_HOST}:{METRICS_PORT}/metrics")

        while True:
            sample = read_sample(client)
            now = time.monotonic()
            POLLS.labels(result="error" if sample is None else "ok").inc()

            # Report connection changes once, not on every poll.
            if (sample is not None) != connected:
                connected = sample is not None
                log(event="modbus_restored" if connected else "modbus_lost")

            if sample is not None and sample["sample_id"] != last_id:
                # A fresh reading. Start a new window if the run changed or one was missed.
                new_run = sample["changeover_id"] != last_changeover
                skipped = last_id is not None and sample["sample_id"] != (last_id + 1) % 65536
                if new_run or skipped:
                    window.clear()
                window.append([sample[field] for field in READING_FIELDS])
                last_id = sample["sample_id"]
                last_changeover = sample["changeover_id"]
                last_fresh = now
                stale = False

                predicted = None
                if len(window) == window.maxlen:
                    with INFERENCE_SECONDS.time():
                        predicted = predict(session, contract, window)
                recommends = predicted is not None and predicted >= cutoff

                FRESH_READINGS.inc()
                STALE.set(0)
                WINDOW_READINGS.set(len(window))
                CHANGEOVER_ID.set(last_changeover)
                for field in READING_FIELDS:
                    SENSOR_READING.labels(sensor=field).set(sample[field])
                PREDICTED_PCT.set(math.nan if predicted is None else predicted)
                RECOMMENDS_SWITCH.set(int(recommends))
                log(
                    sample_id=last_id,
                    changeover_id=last_changeover,
                    window=len(window),
                    predicted_pct=None if predicted is None else round(predicted, 2),
                    recommends_switch=recommends,
                )

            elif not stale and now - last_fresh >= STALE_SECONDS:
                # No fresh reading for too long: never predict from old data.
                stale = True
                window.clear()
                STALE_EVENTS.inc()
                STALE.set(1)
                WINDOW_READINGS.set(0)
                PREDICTED_PCT.set(math.nan)
                RECOMMENDS_SWITCH.set(0)
                log(event="stale", last_sample_id=last_id, seconds=round(now - last_fresh, 1))

            SECONDS_SINCE_FRESH.set(now - last_fresh)
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        pass
    finally:
        client.close()


if __name__ == "__main__":
    main()