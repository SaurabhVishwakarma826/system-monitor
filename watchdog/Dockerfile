# hb-watchdog — runs as a CronJob in the cloud cluster (one pass, exit).
# Build context is this directory:  docker build -t hb-watchdog:1.0.0 ./watchdog
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt /app/watchdog/requirements.txt
RUN pip install --no-cache-dir -r /app/watchdog/requirements.txt

COPY __init__.py watchdog.py state.py db.py notifier.py messages.py \
     /app/watchdog/

# State directory for the database-unreachable rate-limiter marker.
# Owned by the runtime user so the marker can be written without root.
# In the cluster this path is backed by a small PVC; see deploy/cloud.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin hb \
 && mkdir -p /var/lib/hb-watchdog \
 && chown 10001 /var/lib/hb-watchdog
USER 10001

# Package-relative imports, so invoke as a module rather than a script.
CMD ["python", "-m", "watchdog.watchdog"]
