# hb-agent — LOCAL DEVELOPMENT ONLY.
#
# Read this before copying it to the edge host: in production the agent
# does NOT run in a container and does NOT run as a pod. It runs as a
# systemd unit directly on the Calicut host (see deploy/edge and the
# module docstring in hb_agent.py for why). This image exists so
# docker-compose can exercise the full loop locally.
#
# Consequence of running it in a container: /proc/meminfo and
# /proc/stat reflect the host, but nvidia-smi is not present, so the
# heartbeat reports "gpu": []. To exercise the GPU collector for real,
# run local/run-agent-host.sh, which runs the agent natively in a venv.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY hb_agent.py /app/hb_agent.py

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin hb
USER 10001

CMD ["python", "/app/hb_agent.py"]
