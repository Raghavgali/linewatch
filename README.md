# Linewatch

An edge inference service for a brewery water-to-beer changeover. A simulated inline sensor serves readings over Modbus TCP. A Python service polls it, checks that each reading is fresh, runs a small ONNX model on the last 10 seconds, and recommends when the line can switch from drain to product. Prometheus and Grafana watch the service. The whole stack runs with one `docker compose up`.

**Live demo:** https://linewatch-ef74.onrender.com. It runs on a free host that sleeps when idle, so the first load can take about a minute.

> **All data here is synthetic.** The sensor readings come from `generate_changeovers.py`, a simulation informed by published optical, pH and conductivity measurements (sources in [data/README.md](data/README.md)). No real plant, line or customer data is used. Results measure performance against that simulation only.

## Architecture

```mermaid
flowchart LR
    sim["simulator.py<br/>Modbus TCP server<br/>replays 27 test changeovers at 1 Hz"]
    edge["edge_service.py<br/>poll at 4 Hz · freshness checks<br/>10 s window → ONNX CNN"]
    prom["Prometheus<br/>scrapes every 2 s"]
    graf["Grafana<br/>provisioned dashboard"]
    sim -- "8 input registers" --> edge
    edge -- "/metrics :9108" --> prom --> graf
    edge -- "JSON log lines" --> logs[(stdout)]
```

The service only recommends a switch. It never writes to a controller.

## Run it

Requires Docker.

```bash
docker compose up --build
```

| What | Where |
| --- | --- |
| Grafana dashboard (no login) | http://localhost:3000 |
| Prometheus | http://localhost:9090 |
| Edge service metrics | http://localhost:9108/metrics |
| Demo UI | http://localhost:8080 |

Ports bind to `127.0.0.1` only. Stop with `docker compose down`.

The demo UI is separate from the pipeline above. Each browser tab gets its own private simulator inside the `ui` container, so its Play and Freeze controls never disturb the edge service.

**Failure drill.** With the stack running, cut the sensor and bring it back:

```bash
docker compose stop simulator    # edge logs modbus_lost, then stale after 2.5 s
docker compose start simulator   # edge reconnects on its own, logs modbus_restored
```

Grafana shows the failed polls, the stale event and the gap in predictions.

**Without Docker** (Python 3.12):

```bash
uv venv && source .venv/bin/activate && uv pip install -r requirements-runtime.txt
python simulator.py              # terminal 1, Modbus on 127.0.0.1:15020
python edge_service.py           # terminal 2, metrics on 127.0.0.1:9108
python simulator.py --freeze-at 15 --freeze-seconds 5   # replay with a frozen sensor
```

**Hosted demo.** `render.yaml` deploys the demo UI alone on Render's free plan. The image's default command serves the UI on `$PORT`. A public host caps live sessions at 20 at a time (`LINEWATCH_MAX_LIVE`) and ends each one after 15 minutes (`LINEWATCH_LIVE_LIMIT_S`). Replay mode has no limit.

## Sensor registers

Eight input registers (function code 4) from address 0, one unsigned 16-bit word each. The layout lives in [registers.py](registers.py), shared by the simulator, the edge service and the UI.

| Address | Field | Encoding |
| --- | --- | --- |
| 0 | `sample_id` | increments with every fresh reading, wraps at 65536 |
| 1 | `changeover_id` | increments when a new changeover starts |
| 2–4 | `red`, `green`, `blue` | 8-bit transmitted-light counts |
| 5 | `temperature_c` | °C × 100, signed (two's complement) |
| 6 | `ph` | pH × 100 |
| 7 | `conductivity_25c_us_cm` | µS/cm, compensated to 25 °C |

The simulator writes all eight registers in one call, so a read never mixes two samples.

## How the edge service treats its input

Polling at 4 Hz against a 1 Hz sensor means most reads return a reading the service has already seen. The service uses `sample_id`, not the clock, to tell old from new:

- **Fresh reading:** `sample_id` changed. Append it to the 10-reading window.
- **Gap:** `sample_id` skipped a value. Clear the window, because 10 readings in the window must mean 10 consecutive seconds.
- **New changeover:** `changeover_id` changed. Clear the window so one run never leaks into the next.
- **Stale:** no fresh reading for 2.5 s, whether the sensor froze or the connection dropped. Clear the window, stop predicting and report stale. Predictions resume only after 10 new fresh readings.
- **Connection lost:** the Modbus client reconnects on its own. Lost and restored are each logged once, not on every failed poll.

At startup the service checks that the model's input name, shape, type and sensor order match the register layout, and exits with a clear message if not. It then runs one warm-up inference.

## Model

A 1D CNN (8,081 parameters) reads 6 sensors × 10 seconds and predicts the beer fraction in percent. Input scaling is inside the ONNX graph, so the service passes raw engineering units. The input and output contract is in [models/linewatch_cnn.json](models/linewatch_cnn.json). Training and evaluation are in [Linewatch_Training.ipynb](Linewatch_Training.ipynb).

The line is ready at 99.5% beer. A false switch (recommending product while it is still below 99.5%) is the costly mistake, so each model's switch cutoff was set on the validation runs to allow no more false switches than a simple blue-channel cutoff. The CNN's cutoff is 99.71%.

Results on the 27 held-out test runs (2,318 readings, 925 ready):

| Model | MAE (pp) | False switches | Ready readings detected |
| --- | --- | --- | --- |
| Blue-channel cutoff (baseline) | – | 32 (2.3%) | 70 (7.6%) |
| XGBoost | 2.16 | 38 (2.7%) | 266 (28.8%) |
| MLP 64→32 on 5 s average + change | 1.89 | 54 (3.9%) | 602 (65.1%) |
| **1D CNN, FP32 (shipped)** | **1.64** | **50 (3.6%)** | **660 (71.4%)** |
| 1D CNN, INT8 dynamic | 1.64 | 53 (3.8%) | 659 (71.2%) |
| 1D CNN, INT8 static | 1.72 | 87 (6.3%) | 781 (84.4%) |

The hard region is the last half point: within ±0.5 pp of the threshold (124 readings), the CNN made 12 false switches out of 48 not-ready readings.

**Why FP32 ships, not INT8.** INT8 shrinks the model from 49.8 KB to 22–27 KB, but the decision sits on a fine line:

- On validation, dynamic INT8 changed 101 of 2,154 switch decisions, 90 of them within 0.25 pp of the cutoff.
- Static INT8 also quantizes the model's output, in steps of about 0.4 pp. That is coarser than the gap between 99.5% and the cutoff, and it pushed false switches from 50 to 87 on test.
- Neither version was faster here. On Apple silicon (arm64, ONNX Runtime 1.32), the median model-only latency was 8.6 µs for FP32, 13.7 µs for dynamic INT8 and 10.1 µs for static INT8.

Inside the service, one prediction takes about 0.25–1 ms. Most of that is Python building the input array, not the model.

## Metrics

`edge_service.py` serves these at `/metrics`. Gauges go to NaN when there is no prediction, so Grafana shows a gap instead of a stale number.

| Metric | Meaning |
| --- | --- |
| `linewatch_predicted_beer_pct` | latest prediction |
| `linewatch_recommends_switch` | 1 when the prediction reaches the switch cutoff |
| `linewatch_switch_cutoff_pct` | the cutoff in use |
| `linewatch_stale`, `linewatch_seconds_since_fresh_reading` | input freshness |
| `linewatch_stale_events_total` | times the input went stale |
| `linewatch_window_readings` | readings in the window (predictions need 10) |
| `linewatch_polls_total{result}` | Modbus reads, `ok` or `error` |
| `linewatch_inference_seconds` | inference latency histogram |
| `linewatch_sensor_reading{sensor}` | latest value of each sensor |
| `linewatch_model_info{model_file,precision}` | model in use |

## Files

```
docker-compose.yml        the five services
Dockerfile                one slim runtime image (no torch) for simulator, edge service and UI
render.yaml               Render Blueprint for the hosted demo UI
registers.py              Modbus layout, encode and decode
simulator.py              Modbus TCP server replaying synthetic changeovers
edge_service.py           polling, freshness, inference, metrics
poll.py                   minimal poller used while building the protocol layer
dashboard.py, web/        demo UI
prometheus/, grafana/     scrape config, data source and dashboard, all provisioned from files
models/                   FP32 and INT8 ONNX models and the model contract
data/                     synthetic dataset and how it was generated
generate_changeovers.py   dataset generator (seed 42)
```

## Not built yet

- **Startup precision check.** Before serving an INT8 model, run it next to FP32 on saved reference windows on the device itself and refuse INT8 if decisions drift. Kernels differ between ARM and x86, so a model that passed on one may not pass on the other.
- **Advisory to a PLC.** Write the recommendation to a holding register with a heartbeat that expires, so a controller can tell "no switch" from "edge service is down".
- **Confirmation window.** Require several consecutive readings above the cutoff before recommending a switch.
- **Multi-architecture images** for arm64 and amd64.

## Limits

The dataset, sensor behaviour, transition timing and the 99.5% threshold are simulation assumptions. A real line would need calibration and independently labelled measurements before any of these numbers mean anything there.
