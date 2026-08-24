"""
hb-watchdog — classifies every site and drives the alert state machine.

Runs as a CronJob (*/1 * * * *) in the cloud cluster: one process, one
pass, exit. Not a long-running service, so there is no in-memory state
to lose and nothing to leak. All state lives in site_heartbeat, which is
what makes a restart mid-outage a non-event.

Local development mode (HB_WATCHDOG_LOOP=1) runs the same pass in a loop
so docker-compose does not need a cron daemon. The decision code is
identical -- only the invocation differs.

TIME HANDLING
    This process never compares its own clock to anything. Postgres
    computes every duration (NOW() - last_seen_at, NOW() - state_since,
    NOW() - last_alert_at) and hands them over as seconds. A wrong clock
    on the edge host cannot affect outage accounting, and a wrong clock
    on this pod cannot either. The one exception is the local
    rate-limiter for database-unreachable alerts, which by definition
    cannot ask the database what time it is; that is called out below.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

from . import db, messages
from .notifier import Notifier, NotifierError, build_notifier_from_env
from .state import (
    STATE_DEGRADED,
    STATE_DOWN,
    STATE_OK,
    VALID_STATES,
    Thresholds,
    classify,
    evaluate_breaches,
    is_alert_due,
    parse_ladder,
)

SERVICE_VERSION = "1.0.0"


# --------------------------------------------------------------------------
# Structured logging to stdout
# --------------------------------------------------------------------------

class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname.lower(),
            "component": "hb-watchdog",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z",
                                time.localtime(record.created)),
            "event": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


_logger = logging.getLogger("hb_watchdog")
_logger.setLevel(os.environ.get("HB_LOG_LEVEL", "INFO").upper())
_handler = logging.StreamHandler(sys.stdout)
_handler.setFormatter(JsonFormatter())
_logger.handlers = [_handler]
_logger.propagate = False


def log(level: str, event: str, **fields: Any) -> None:
    getattr(_logger, level)(event, extra={"fields": fields})


def _log_adapter(level: str, event: str, fields: dict[str, Any]) -> None:
    """Adapter matching the callable that notifier.py expects."""
    log(level, event, **fields)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log("warn", "bad_float_env", env=name, value=raw, using=default)
        return default


def _env_int(name: str, default: int) -> int:
    return int(_env_float(name, float(default)))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


class Config:
    def __init__(self) -> None:
        # Seconds of silence before a site is DOWN. Default 300 = five
        # 60s beats, chosen over 180 so a short flap on a consumer link
        # does not page anyone.
        self.grace_s = _env_float("HB_GRACE_SECONDS", 300.0)
        self.ladder_spec = os.environ.get("HB_ESCALATION_LADDER", "15m,1h,6h")
        self.ladder = parse_ladder(self.ladder_spec)
        self.thresholds = Thresholds(
            cpu_pct=_env_float("HB_THRESHOLD_CPU_PCT", 90.0),
            mem_pct=_env_float("HB_THRESHOLD_MEM_PCT", 90.0),
            vram_pct=_env_float("HB_THRESHOLD_VRAM_PCT", 90.0),
            disk_pct=_env_float("HB_THRESHOLD_DISK_PCT", 90.0),
        )
        self.subject_prefix = os.environ.get(
            "HB_ALERT_SUBJECT_PREFIX", "[health-monitor]"
        )
        # Loop mode is for local development only; production is a CronJob.
        self.loop = _env_bool("HB_WATCHDOG_LOOP", False)
        self.loop_interval_s = _env_float("HB_WATCHDOG_INTERVAL_S", 60.0)
        # Where the database-unreachable rate-limiter keeps its marker.
        self.state_dir = Path(os.environ.get("HB_STATE_DIR",
                                             "/var/lib/hb-watchdog"))
        self.db_alert_interval_s = _env_float("HB_DB_ALERT_INTERVAL_S", 900.0)
        self.prune_enabled = _env_bool("HB_PRUNE_ENABLED", True)
        self.history_retention_days = _env_int("HB_HISTORY_RETENTION_DAYS", 30)
        # Prune once an hour rather than every minute: the DELETE is
        # cheap but pointless to repeat 60 times.
        self.prune_at_minute = _env_int("HB_PRUNE_AT_MINUTE", 7)
        self.advisory_lock_key = _env_int("HB_ADVISORY_LOCK_KEY", 815421)

    def describe(self) -> dict[str, Any]:
        return {
            "grace_s": self.grace_s,
            "ladder": self.ladder_spec,
            "ladder_gaps_s": self.ladder,
            "thresholds": {
                "cpu_pct": self.thresholds.cpu_pct,
                "mem_pct": self.thresholds.mem_pct,
                "vram_pct": self.thresholds.vram_pct,
                "disk_pct": self.thresholds.disk_pct,
            },
            "loop": self.loop,
            "loop_interval_s": self.loop_interval_s,
            "state_dir": str(self.state_dir),
            "prune_enabled": self.prune_enabled,
            "history_retention_days": self.history_retention_days,
        }


# --------------------------------------------------------------------------
# Database-unreachable alert path
#
# This is its own alert with its own wording, and it must never be
# rendered as "all sites are down". When the table cannot be read we know
# nothing about any site, and saying otherwise sends someone to the wrong
# runbook.
#
# The rate-limiter marker has to live on local disk, because the thing we
# would normally persist state in is the thing that is unreachable. In
# the cloud that directory is a small PVC (see deploy/cloud). If it is
# not writable, we deliberately fail loud: alert on every run rather than
# stay quiet, and log the reason.
# --------------------------------------------------------------------------

DB_MARKER_NAME = "db_unreachable.json"


def _marker_path(cfg: Config) -> Path:
    return cfg.state_dir / DB_MARKER_NAME


def _read_marker(cfg: Config) -> dict[str, Any] | None:
    path = _marker_path(cfg)
    try:
        with path.open("r") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        log("warn", "db_marker_unreadable", path=str(path), error=str(exc))
        return None


def _write_marker(cfg: Config, data: dict[str, Any]) -> None:
    path = _marker_path(cfg)
    try:
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w") as fh:
            json.dump(data, fh)
        tmp.replace(path)
    except OSError as exc:
        # Loud, not silent. Without this marker the DB-down alert cannot
        # be rate-limited and will repeat every run.
        log("error", "db_marker_unwritable", path=str(path), error=str(exc),
            consequence="database-unreachable alerts cannot be rate-limited "
                        "and will repeat every run until the state dir is "
                        "writable")


def _clear_marker(cfg: Config) -> None:
    try:
        _marker_path(cfg).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log("warn", "db_marker_unremovable", error=str(exc))


def handle_db_unreachable(cfg: Config, notifier: Notifier,
                          error: str) -> int:
    """
    Returns a process exit code: 0 if the situation was reported (the
    watchdog did its job), 1 if even the alert could not be delivered.
    """
    # time.time() here, not the DB clock, for the obvious reason. This
    # only rate-limits a local alert; it never touches outage accounting.
    now = time.time()
    marker = _read_marker(cfg)
    first_failed_at = (marker or {}).get("first_failed_at", now)
    consecutive = int((marker or {}).get("consecutive", 0)) + 1
    last_alert_at = (marker or {}).get("last_alert_at")

    should_alert = (
        last_alert_at is None
        or (now - float(last_alert_at)) >= cfg.db_alert_interval_s
    )

    log("error", "db_unreachable", error=error, consecutive=consecutive,
        blind_for_s=round(now - float(first_failed_at), 1),
        alerting=should_alert)

    exit_code = 0
    if should_alert:
        subject, body = messages.db_unreachable_alert(
            error=error, consecutive=consecutive, prefix=cfg.subject_prefix
        )
        try:
            notifier.send(subject, body)
            last_alert_at = now
            log("info", "alert_sent", kind="db_unreachable",
                target=notifier.describe)
        except NotifierError as exc:
            # Database down AND mail down. Nothing can be reported;
            # exit non-zero so the failed Job is at least visible in
            # `kubectl get jobs`.
            log("error", "alert_send_failed", kind="db_unreachable",
                error=str(exc))
            exit_code = 1

    _write_marker(cfg, {
        "first_failed_at": first_failed_at,
        "last_alert_at": last_alert_at,
        "consecutive": consecutive,
    })
    return exit_code


def handle_db_recovered(cfg: Config, notifier: Notifier) -> None:
    """Called on a successful connect. No-op unless we were blind."""
    marker = _read_marker(cfg)
    if not marker:
        return
    blind_for = None
    first_failed_at = marker.get("first_failed_at")
    if first_failed_at is not None:
        blind_for = max(0.0, time.time() - float(first_failed_at))
    log("info", "db_recovered", blind_for_s=None if blind_for is None
        else round(blind_for, 1))
    # Only announce recovery if we actually told anyone we were blind.
    if marker.get("last_alert_at") is not None:
        subject, body = messages.db_recovered_alert(blind_for,
                                                    cfg.subject_prefix)
        try:
            notifier.send(subject, body)
            log("info", "alert_sent", kind="db_recovered",
                target=notifier.describe)
        except NotifierError as exc:
            log("error", "alert_send_failed", kind="db_recovered",
                error=str(exc))
            # Keep the marker so the next run retries the announcement.
            return
    _clear_marker(cfg)


# --------------------------------------------------------------------------
# Per-site state machine
# --------------------------------------------------------------------------

def _outage_duration_s(row: db.SiteRow) -> float:
    """
    How long the site was actually in its previous non-OK state.

    elapsed_in_state_s runs to *now*, but the site came back when its
    newest heartbeat landed, which was age_s ago. The difference is the
    real duration, accurate to within one tick. Reporting
    elapsed_in_state_s directly would overstate every outage by however
    long this run took to notice the recovery.
    """
    return max(0.0, row.elapsed_in_state_s - row.age_s)


def process_site(cfg: Config, conn: Any, notifier: Notifier,
                 row: db.SiteRow) -> None:
    breaches = evaluate_breaches(row.payload, cfg.thresholds)
    new_state = classify(row.age_s, breaches, cfg.grace_s)

    old_state = row.alert_state
    if old_state not in VALID_STATES:
        log("warn", "unknown_alert_state", site_id=row.site_id,
            found=old_state, treating_as=STATE_OK)
        old_state = STATE_OK

    log("info", "site_classified", site_id=row.site_id,
        old_state=old_state, new_state=new_state,
        age_s=round(row.age_s, 1), grace_s=cfg.grace_s,
        elapsed_in_state_s=round(row.elapsed_in_state_s, 1),
        since_last_alert_s=None if row.since_last_alert_s is None
        else round(row.since_last_alert_s, 1),
        breaches=breaches)

    transitioned = new_state != old_state
    subject = body = None
    kind = None

    if transitioned:
        if new_state == STATE_DOWN:
            kind = "down"
            subject, body = messages.down_alert(
                site_id=row.site_id, age_s=row.age_s,
                elapsed_in_state_s=0.0, is_escalation=False,
                payload=row.payload, grace_s=cfg.grace_s,
                ladder_spec=cfg.ladder_spec,
                last_seen_at_iso=row.last_seen_at_iso,
                prefix=cfg.subject_prefix)
        elif new_state == STATE_DEGRADED and old_state == STATE_DOWN:
            kind = "down_to_degraded"
            subject, body = messages.down_to_degraded_alert(
                site_id=row.site_id,
                outage_duration_s=_outage_duration_s(row),
                breaches=breaches, payload=row.payload,
                grace_s=cfg.grace_s, ladder_spec=cfg.ladder_spec,
                prefix=cfg.subject_prefix)
        elif new_state == STATE_DEGRADED:
            kind = "degraded"
            subject, body = messages.degraded_alert(
                site_id=row.site_id, breaches=breaches,
                is_escalation=False, elapsed_in_state_s=0.0,
                payload=row.payload, grace_s=cfg.grace_s,
                ladder_spec=cfg.ladder_spec, prefix=cfg.subject_prefix)
        else:  # new_state == STATE_OK
            kind = "recovery"
            subject, body = messages.recovery_alert(
                site_id=row.site_id, previous_state=old_state,
                outage_duration_s=_outage_duration_s(row),
                age_s=row.age_s, payload=row.payload,
                grace_s=cfg.grace_s, ladder_spec=cfg.ladder_spec,
                prefix=cfg.subject_prefix)

        # Record the transition before attempting delivery. If the send
        # fails, last_alert_at stays where it was, which makes the next
        # run see an un-alerted state and retry. The state machine must
        # not depend on SMTP being up.
        db.set_state(conn, row.site_id, new_state)
        log("info", "state_transition", site_id=row.site_id,
            from_state=old_state, to_state=new_state)

    elif new_state != STATE_OK:
        # Same non-OK state as before: the escalation ladder decides.
        if is_alert_due(row.elapsed_in_state_s, row.since_last_alert_s,
                        cfg.ladder):
            if new_state == STATE_DOWN:
                kind = "down_escalation"
                subject, body = messages.down_alert(
                    site_id=row.site_id, age_s=row.age_s,
                    elapsed_in_state_s=row.elapsed_in_state_s,
                    is_escalation=True, payload=row.payload,
                    grace_s=cfg.grace_s, ladder_spec=cfg.ladder_spec,
                    last_seen_at_iso=row.last_seen_at_iso,
                    prefix=cfg.subject_prefix)
            else:
                kind = "degraded_escalation"
                subject, body = messages.degraded_alert(
                    site_id=row.site_id, breaches=breaches,
                    is_escalation=True,
                    elapsed_in_state_s=row.elapsed_in_state_s,
                    payload=row.payload, grace_s=cfg.grace_s,
                    ladder_spec=cfg.ladder_spec,
                    prefix=cfg.subject_prefix)
        else:
            log("debug", "alert_suppressed_by_ladder", site_id=row.site_id,
                state=new_state,
                elapsed_in_state_s=round(row.elapsed_in_state_s, 1),
                since_last_alert_s=None if row.since_last_alert_s is None
                else round(row.since_last_alert_s, 1))

    if subject is None or body is None:
        return

    try:
        notifier.send(subject, body)
    except NotifierError as exc:
        log("error", "alert_send_failed", site_id=row.site_id, kind=kind,
            error=str(exc),
            consequence="last_alert_at not stamped; will retry next run")
        return

    # Only now, after confirmed delivery, does the ladder advance.
    db.stamp_alert(conn, row.site_id)
    log("info", "alert_sent", site_id=row.site_id, kind=kind,
        subject=subject, target=notifier.describe)


# --------------------------------------------------------------------------
# One pass
# --------------------------------------------------------------------------

def run_once(cfg: Config, notifier: Notifier) -> int:
    try:
        conn = db.connect()
    except Exception as exc:  # noqa: BLE001
        return handle_db_unreachable(cfg, notifier,
                                     f"{type(exc).__name__}: {exc}")

    try:
        handle_db_recovered(cfg, notifier)

        if not db.try_advisory_lock(conn, cfg.advisory_lock_key):
            # Another watchdog run is in flight. Exiting is correct:
            # the other run will do the work, and doing it twice risks
            # duplicate alerts.
            log("info", "run_skipped",
                reason="another watchdog run holds the advisory lock")
            return 0

        rows = db.fetch_sites(conn)
        if not rows:
            log("warn", "no_sites",
                detail="site_heartbeat is empty; no site has ever "
                       "heartbeated, so there is nothing to classify")
        for row in rows:
            try:
                process_site(cfg, conn, notifier, row)
            except Exception as exc:  # noqa: BLE001
                # One bad row must not stop the other sites from being
                # evaluated.
                log("error", "site_processing_failed", site_id=row.site_id,
                    error=str(exc), error_type=type(exc).__name__)

        if cfg.prune_enabled:
            # time.localtime() only picks the hour slot to prune in; a
            # skewed clock here changes which minute we prune, nothing
            # more. Retention itself is computed by Postgres.
            if time.localtime().tm_min == cfg.prune_at_minute:
                deleted = db.prune_history(conn,
                                           cfg.history_retention_days)
                log("info", "history_pruned", rows_deleted=deleted,
                    retention_days=cfg.history_retention_days)
        return 0
    except Exception as exc:  # noqa: BLE001
        # The connection succeeded but something else broke mid-pass.
        # This is not the "database unreachable" path.
        log("error", "run_failed", error=str(exc),
            error_type=type(exc).__name__)
        return 1
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    try:
        cfg = Config()
    except ValueError as exc:
        log("error", "config_invalid", error=str(exc))
        return 2

    notifier = build_notifier_from_env(_log_adapter)
    log("info", "starting", version=SERVICE_VERSION,
        notifier=notifier.describe, **cfg.describe())

    if not cfg.loop:
        return run_once(cfg, notifier)

    stop = {"flag": False}

    def _handle(signum: int, _frame: Any) -> None:
        log("info", "shutdown_signal", signal=signal.Signals(signum).name)
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)

    log("info", "loop_mode", interval_s=cfg.loop_interval_s,
        note="local development only; production runs as a CronJob")
    while not stop["flag"]:
        started = time.monotonic()
        run_once(cfg, notifier)
        deadline = started + cfg.loop_interval_s
        while not stop["flag"] and time.monotonic() < deadline:
            time.sleep(min(0.5, deadline - time.monotonic()))
    log("info", "stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
