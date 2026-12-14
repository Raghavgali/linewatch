# One image for the simulator, the edge service and the demo UI.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.10.12 /uv /usr/local/bin/uv

WORKDIR /app
COPY requirements-runtime.txt .
RUN uv pip install --system --no-cache -r requirements-runtime.txt

COPY registers.py simulator.py edge_service.py poll.py dashboard.py ./
COPY models/ models/
COPY data/changeovers.jsonl data/
COPY web/ web/

# Print logs as they happen, keep onnxruntime's usage telemetry off, and do not run as root.
ENV PYTHONUNBUFFERED=1 \
    ORT_DISABLE_TELEMETRY=1
RUN useradd --system --no-create-home linewatch
USER linewatch

# Default: the demo UI. Hosts such as Render set PORT; Compose overrides this per service.
CMD ["sh", "-c", "exec python dashboard.py --host 0.0.0.0 --port ${PORT:-8080}"]
