# hb-ingest — cloud-side heartbeat receiver.
# Build context is this directory:  docker build -t hb-ingest:1.0.0 ./ingest
FROM python:3.12-slim

# Fail fast and log immediately; without this, stdout buffering can lose
# the last lines of a crashing container.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Requirements first so the layer cache survives code edits.
COPY requirements.txt /app/ingest/requirements.txt
RUN pip install --no-cache-dir -r /app/ingest/requirements.txt

COPY __init__.py app.py db.py models.py /app/ingest/

# Run unprivileged. Nothing here needs root.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin hb
USER 10001

EXPOSE 8000

# One worker: throughput is one request per site per minute. More
# workers would just multiply idle Postgres connections.
CMD ["uvicorn", "ingest.app:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--no-access-log"]
