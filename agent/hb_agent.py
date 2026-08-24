#!/usr/bin/env python3
"""
hb-agent — dead-man-switch heartbeat sender for the Calicut edge host.

WHAT THIS PROVES
    The arrival of a POST is the entire health signal. If a heartbeat
    lands, the box is powered on AND has a working outbound path to the
    cloud. If heartbeats stop, one of those two is false. That is the
    whole design. The metrics in the payload are telemetry for
    forensics -- "what did the box look like in the minutes before it
    went dark" -- and for DEGRADED classification. They are not what
    makes the site "up".

WHY THIS IS A SYSTEMD UNIT AND NOT A POD
    This is the important design decision, so it is worth being explicit.

    1. A pod cannot report that its own cluster is dead. If hb-agent ran
       inside MicroK8s and the kubelet, containerd, or the API server
       wedged, the heartbeat would stop and the cloud would page someone
       for "server down" when the server is fine. The alert would be
       true but misleading, which is worse than no alert.
    2. A pod's lifecycle is owned by the thing we are trying to observe.
       A dead-man switch must not share a failure domain with its
       subject. systemd is started by PID 1 at boot, long before
       MicroK8s, and survives every cluster-level failure short of a
       kernel panic or power loss -- which are exactly the events we
       want reported by silence.
    3. Restart semantics are simpler and stronger. Restart=always with
       RestartSec=10 in a unit file has no image pull, no scheduler, no
       CNI, and no admission webhook between a crash and a restart.
    4. It reads host state directly. /proc, /sys and nvidia-smi describe
       the physical machine without any hostPath mounts, privileged
       containers, or device plugins.

    Consequence to keep in mind: this process is deliberately outside
    the cluster, so nothing in the cluster monitors it. It is monitored
    by the cloud noticing its silence. That is the point.

SECURITY
    This process never holds database credentials. It knows one URL and
    one bearer token, both from an env file that is root-owned 0600.
    Compromising the edge host yields the ability to write heartbeats,
    and nothing else.

FAILURE POLICY
    A failed POST is logged and dropped. There is no retry queue, no
    spooling to disk, no backlog. Retrying is what the next tick is
    for, and an unbounded queue would eventually replay a flood of
    stale heartbeats that assert a health state that is no longer true.
    A missed POST is not an error to be papered over -- it is the signal.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from typing import Any

import requests

AGENT_VERSION = "1.0.0"


# --------------------------------------------------------------------------
# Configuration. Every value is an env var with a documented default.
# --------------------------------------------------------------------------

def _env_str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        log("warn", "bad_int_env", env=name, value=raw, using=default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        log("warn", "bad_float_env", env=name, value=raw, using=default)
        return default


class Config:
    def __init__(self) -> None:
        # Identity of this site. Primary key in the cloud database.
        self.site_id = _env_str("HB_SITE_ID", "calicut")
        # Full URL of the cloud ingest route, e.g.
        # https://hb.example.com/v1/heartbeat
        self.ingest_url = _env_str("HB_INGEST_URL", "")
        # Shared bearer token. Validated by hb-ingest against a K8s Secret.
        self.token = _env_str("HB_TOKEN", "")
        # Seconds between beats. The cloud grace period must be a
        # multiple of this; default cloud grace is 300s = 5 beats.
        self.tick_seconds = _env_float("HB_TICK_SECONDS", 60.0)
        # Per-request timeout. Must stay well under tick_seconds so a
        # hung connection cannot delay the next beat.
        self.http_timeout = _env_float("HB_HTTP_TIMEOUT_S", 10.0)
        # Comma-separated mount points to report disk usage for.
        # Add the ML data volume here if it lives on its own mount.
        self.disk_mounts = [
            m.strip()
            for m in _env_str("HB_DISK_MOUNTS", "/").split(",")
            if m.strip()
        ]
        # Path to a CA bundle if the ingest endpoint uses a private or
        # self-signed certificate. Empty means "use the system trust
        # store". TLS verification is never disabled.
        self.ca_bundle = _env_str("HB_CA_BUNDLE", "")
        # Set to "1" to log the assembled payload every tick. Noisy.
        self.debug_payload = _env_str("HB_DEBUG_PAYLOAD", "0") == "1"
        # Absolute path to nvidia-smi, if it is not on PATH.
        self.nvidia_smi = _env_str("HB_NVIDIA_SMI", "nvidia-smi")
        # Seconds to allow nvidia-smi before giving up on it.
        self.nvidia_smi_timeout = _env_float("HB_NVIDIA_SMI_TIMEOUT_S", 5.0)

    def validate(self) -> list[str]:
        problems = []
        if not self.ingest_url:
            problems.append("HB_INGEST_URL is required")
        elif not self.ingest_url.startswith(("http://", "https://")):
            problems.append("HB_INGEST_URL must start with http:// or https://")
        if not self.token:
            problems.append("HB_TOKEN is required")
        if self.tick_seconds <= 0:
            problems.append("HB_TICK_SECONDS must be > 0")
        if self.http_timeout >= self.tick_seconds:
            problems.append(
                "HB_HTTP_TIMEOUT_S must be less than HB_TICK_SECONDS, "
                "otherwise a hung request delays the next beat"
            )
        if self.ca_bundle and not os.path.exists(self.ca_bundle):
            problems.append(f"HB_CA_BUNDLE does not exist: {self.ca_bundle}")
        return problems


# --------------------------------------------------------------------------
# Structured logging to stdout. journald collects it on the edge host.
# --------------------------------------------------------------------------

def log(level: str, event: str, **fields: Any) -> None:
    record = {
        "level": level,
        "component": "hb-agent",
        # This timestamp is for the local log only. It is never sent to
        # the cloud -- the database stamps arrival time. A wrong clock on
        # this host must not be able to corrupt the outage record.
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "event": event,
    }
    record.update(fields)
    try:
        print(json.dumps(record, default=str), flush=True)
    except (BrokenPipeError, ValueError):
        pass


# --------------------------------------------------------------------------
# Metric collection. Standard library only; /proc and /sys are read
# directly rather than shelling out or depending on psutil.
# Every collector is individually fault-tolerant: a collector that fails
# returns None or [] and the heartbeat still goes out. Losing a metric
# must never cost us the beat itself.
# --------------------------------------------------------------------------

def read_uptime_s() -> float | None:
    try:
        with open("/proc/uptime", "r") as fh:
            return round(float(fh.read().split()[0]), 1)
    except (OSError, ValueError, IndexError) as exc:
        log("warn", "collector_failed", metric="uptime", error=str(exc))
        return None


def read_load_avg() -> list[float] | None:
    try:
        return [round(v, 2) for v in os.getloadavg()]
    except OSError as exc:
        log("warn", "collector_failed", metric="load_avg", error=str(exc))
        return None


def _read_cpu_jiffies() -> tuple[int, int] | None:
    """Return (busy, total) jiffies from the aggregate 'cpu' line."""
    try:
        with open("/proc/stat", "r") as fh:
            for line in fh:
                if line.startswith("cpu "):
                    parts = [int(v) for v in line.split()[1:]]
                    # user nice system idle iowait irq softirq steal ...
                    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
                    total = sum(parts)
                    return total - idle, total
    except (OSError, ValueError) as exc:
        log("warn", "collector_failed", metric="cpu", error=str(exc))
    return None


class CpuSampler:
    """
    CPU utilisation is a rate, not an instantaneous value, so it needs
    two samples. We keep the previous tick's sample and report the
    average over the whole inter-tick interval -- which is more useful
    than a 1s spot check, since it cannot miss a spike between beats.
    The very first tick has no previous sample, so it takes a short
    in-line sample rather than reporting null.
    """

    def __init__(self) -> None:
        self._prev = _read_cpu_jiffies()

    def sample(self) -> float | None:
        cur = _read_cpu_jiffies()
        if cur is None:
            return None
        prev = self._prev
        self._prev = cur
        if prev is None:
            return None
        busy_delta = cur[0] - prev[0]
        total_delta = cur[1] - prev[1]
        if total_delta <= 0:
            # Counter did not advance (or wrapped after a reboot).
            return None
        return round(max(0.0, min(100.0, 100.0 * busy_delta / total_delta)), 1)

    def prime(self) -> None:
        """Take a short sample so the first heartbeat carries a real value."""
        if self._prev is None:
            self._prev = _read_cpu_jiffies()
            return
        time.sleep(0.5)
        self._prev = _read_cpu_jiffies() or self._prev


def read_memory() -> dict[str, Any]:
    """
    MemAvailable is the kernel's own estimate of what a new workload
    could claim, so used = MemTotal - MemAvailable. Using MemFree here
    would report a box with a healthy page cache as nearly full.
    """
    out: dict[str, Any] = {}
    try:
        vals: dict[str, int] = {}
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    vals[key] = int(rest.split()[0])  # kB
        total_kb = vals.get("MemTotal")
        avail_kb = vals.get("MemAvailable")
        if total_kb and avail_kb is not None:
            used_kb = total_kb - avail_kb
            out["mem_total_mb"] = round(total_kb / 1024, 1)
            out["mem_used_mb"] = round(used_kb / 1024, 1)
            out["mem_used_pct"] = round(100.0 * used_kb / total_kb, 1)
        swap_total_kb = vals.get("SwapTotal")
        swap_free_kb = vals.get("SwapFree")
        if swap_total_kb is not None and swap_free_kb is not None:
            if swap_total_kb == 0:
                out["swap_used_pct"] = 0.0
            else:
                out["swap_used_pct"] = round(
                    100.0 * (swap_total_kb - swap_free_kb) / swap_total_kb, 1
                )
    except (OSError, ValueError, IndexError) as exc:
        log("warn", "collector_failed", metric="memory", error=str(exc))
    return out


def read_disks(mounts: list[str]) -> list[dict[str, Any]]:
    """
    used_pct uses df semantics: used / (used + available). The raw
    total includes root-reserved blocks that an unprivileged writer can
    never use, so used/total would under-report how full the disk
    effectively is.
    """
    results = []
    for mount in mounts:
        try:
            st = os.statvfs(mount)
        except OSError as exc:
            log("warn", "collector_failed", metric="disk", mount=mount, error=str(exc))
            results.append({"mount": mount, "used_pct": None, "error": str(exc)})
            continue
        used_blocks = st.f_blocks - st.f_bfree
        avail_blocks = st.f_bavail
        denom = used_blocks + avail_blocks
        used_pct = round(100.0 * used_blocks / denom, 1) if denom > 0 else None
        results.append(
            {
                "mount": mount,
                "used_pct": used_pct,
                "total_gb": round(st.f_blocks * st.f_frsize / 1024**3, 1),
                "avail_gb": round(st.f_bavail * st.f_frsize / 1024**3, 1),
            }
        )
    return results


GPU_QUERY_FIELDS = (
    "index,name,temperature.gpu,utilization.gpu,memory.total,memory.used"
)


def read_gpus(cfg: Config) -> list[dict[str, Any]]:
    """
    Shell out to nvidia-smi. There is no stdlib path to NVML, and
    importing pynvml would add a dependency for one number.

    A missing or broken nvidia-smi returns [] and is logged once per
    tick at warn level. It must never take down the heartbeat: a host
    whose GPU driver has fallen over is exactly when we most need the
    beat to keep arriving.
    """
    cmd = [
        cfg.nvidia_smi,
        f"--query-gpu={GPU_QUERY_FIELDS}",
        "--format=csv,noheader,nounits",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=cfg.nvidia_smi_timeout,
            check=False,
        )
    except FileNotFoundError:
        log("warn", "gpu_unavailable", reason="nvidia-smi not found",
            path=cfg.nvidia_smi)
        return []
    except subprocess.TimeoutExpired:
        log("warn", "gpu_unavailable", reason="nvidia-smi timed out",
            timeout_s=cfg.nvidia_smi_timeout)
        return []
    except OSError as exc:
        log("warn", "gpu_unavailable", reason="nvidia-smi exec failed",
            error=str(exc))
        return []

    if proc.returncode != 0:
        log("warn", "gpu_unavailable", reason="nvidia-smi non-zero exit",
            returncode=proc.returncode, stderr=proc.stderr.strip()[:300])
        return []

    gpus: list[dict[str, Any]] = []
    for line in proc.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue

        def num(raw: str) -> float | None:
            # nvidia-smi prints "[N/A]" for unsupported sensors.
            try:
                return float(raw)
            except ValueError:
                return None

        total_mb = num(parts[4])
        used_mb = num(parts[5])
        vram_pct = None
        if total_mb and used_mb is not None and total_mb > 0:
            vram_pct = round(100.0 * used_mb / total_mb, 1)
        gpus.append(
            {
                "index": int(parts[0]) if parts[0].isdigit() else None,
                "name": parts[1],
                "temp_c": num(parts[2]),
                "util_pct": num(parts[3]),
                "vram_total_mb": total_mb,
                "vram_used_mb": used_mb,
                "vram_used_pct": vram_pct,
            }
        )
    return gpus


def collect_metrics(cfg: Config, cpu: CpuSampler) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "uptime_s": read_uptime_s(),
        "load_avg": read_load_avg(),
        "cpu_pct": cpu.sample(),
    }
    metrics.update(read_memory())
    metrics["disk"] = read_disks(cfg.disk_mounts)
    metrics["gpu"] = read_gpus(cfg)
    return metrics


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------

def build_payload(cfg: Config, metrics: dict[str, Any]) -> dict[str, Any]:
    """
    Note what is absent: there is no timestamp field. The agent does not
    tell the cloud what time it is. last_seen_at is stamped by the
    database server clock on arrival, so a wrong, drifted, or
    deliberately tampered clock on this host has no effect on outage
    accounting. hb-ingest rejects unknown top-level fields, so adding a
    timestamp here would be a 422, not a silent trust of client time.
    """
    return {
        "site_id": cfg.site_id,
        "agent_version": AGENT_VERSION,
        "metrics": metrics,
    }


def post_heartbeat(cfg: Config, session: requests.Session,
                   payload: dict[str, Any]) -> None:
    """
    Raises on failure. The caller logs and moves on to the next tick;
    nothing is queued or retried in-process.
    """
    verify: bool | str = cfg.ca_bundle if cfg.ca_bundle else True
    resp = session.post(
        cfg.ingest_url,
        json=payload,
        headers={
            "Authorization": f"Bearer {cfg.token}",
            "Content-Type": "application/json",
            "User-Agent": f"hb-agent/{AGENT_VERSION}",
        },
        timeout=cfg.http_timeout,
        verify=verify,
    )
    if resp.status_code >= 400:
        raise requests.HTTPError(
            f"ingest returned {resp.status_code}: {resp.text[:200]}"
        )


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

class Shutdown:
    """SIGTERM from systemd means stop cleanly, not crash."""

    def __init__(self) -> None:
        self.requested = False
        signal.signal(signal.SIGTERM, self._handle)
        signal.signal(signal.SIGINT, self._handle)

    def _handle(self, signum: int, _frame: Any) -> None:
        log("info", "shutdown_signal", signal=signal.Signals(signum).name)
        self.requested = True


def main() -> int:
    cfg = Config()
    problems = cfg.validate()
    if problems:
        for p in problems:
            log("error", "config_invalid", problem=p)
        # Exit non-zero. systemd's Restart=always will retry every
        # RestartSec, which is the right behaviour: a missing env file is
        # an operator error and the resulting silence pages someone.
        return 2

    log("info", "starting", version=AGENT_VERSION, site_id=cfg.site_id,
        ingest_url=cfg.ingest_url, tick_seconds=cfg.tick_seconds,
        disk_mounts=cfg.disk_mounts,
        ca_bundle=cfg.ca_bundle or "system-trust-store")

    shutdown = Shutdown()
    cpu = CpuSampler()
    cpu.prime()

    # One session for connection reuse. Explicitly no urllib3 Retry
    # adapter: in-request retries would blur the tick boundary and could
    # outlast http_timeout. One attempt per tick, by design.
    session = requests.Session()

    consecutive_failures = 0
    sent = 0
    next_tick = time.monotonic()

    while not shutdown.requested:
        tick_started = time.monotonic()
        try:
            metrics = collect_metrics(cfg, cpu)
            payload = build_payload(cfg, metrics)
            if cfg.debug_payload:
                log("debug", "payload", payload=payload)
            post_heartbeat(cfg, session, payload)
        except requests.RequestException as exc:
            # Network error, TLS failure, timeout, or a 4xx/5xx from
            # ingest. Log it and drop it. No queue, no backoff, no
            # crash -- the next tick is the retry, and sustained failure
            # is supposed to surface as silence in the cloud.
            consecutive_failures += 1
            log("error", "post_failed", error=str(exc),
                error_type=type(exc).__name__,
                consecutive_failures=consecutive_failures)
        except Exception as exc:  # noqa: BLE001
            # Belt and braces. An unexpected bug in a collector must not
            # kill the only thing that reports this host is alive.
            consecutive_failures += 1
            log("error", "tick_failed_unexpected", error=str(exc),
                error_type=type(exc).__name__,
                consecutive_failures=consecutive_failures)
        else:
            sent += 1
            if consecutive_failures:
                log("info", "post_recovered",
                    after_failures=consecutive_failures)
            consecutive_failures = 0
            log("info", "heartbeat_sent", site_id=cfg.site_id,
                total_sent=sent,
                took_ms=round((time.monotonic() - tick_started) * 1000, 1))

        # Fixed-rate tick: schedule from the previous target, not from
        # "now", so a slow request does not make the interval drift.
        next_tick += cfg.tick_seconds
        sleep_for = next_tick - time.monotonic()
        if sleep_for < 0:
            # We overran a whole tick. Resync rather than accumulate a
            # debt of instant back-to-back beats.
            log("warn", "tick_overrun", behind_s=round(-sleep_for, 2))
            next_tick = time.monotonic()
            sleep_for = 0.0
        # Sleep in slices so SIGTERM is honoured promptly instead of
        # waiting out a full tick.
        deadline = time.monotonic() + sleep_for
        while not shutdown.requested and time.monotonic() < deadline:
            time.sleep(min(0.5, deadline - time.monotonic()))

    log("info", "stopped", total_sent=sent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
