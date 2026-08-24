"""
Pure decision logic for hb-watchdog.

Everything in here is a plain function over plain values: no database,
no SMTP, no clock. That is deliberate -- the escalation ladder is the
subtlest part of the whole system, and it needs to be unit-testable
without standing up Postgres or waiting six hours.

All time inputs are *durations in seconds*, already computed by Postgres
from the database server clock. This module never reads a clock itself,
which is what makes it both testable and immune to edge-host clock skew.
"""

from __future__ import annotations

from typing import Any

# Valid values for site_heartbeat.alert_state.
STATE_OK = "OK"
STATE_DOWN = "DOWN"
STATE_DEGRADED = "DEGRADED"
VALID_STATES = (STATE_OK, STATE_DOWN, STATE_DEGRADED)


# --------------------------------------------------------------------------
# Threshold evaluation
# --------------------------------------------------------------------------

class Thresholds:
    """
    Percentages above which a metric counts as a breach. A breach on a
    *fresh* heartbeat is what DEGRADED means.

    GPU temperature is collected but is intentionally NOT a trigger --
    it is reported in the alert body for context only.
    """

    def __init__(self, cpu_pct: float = 90.0, mem_pct: float = 90.0,
                 vram_pct: float = 90.0, disk_pct: float = 90.0) -> None:
        self.cpu_pct = cpu_pct
        self.mem_pct = mem_pct
        self.vram_pct = vram_pct
        self.disk_pct = disk_pct


def evaluate_breaches(payload: dict[str, Any] | None,
                      t: Thresholds) -> list[str]:
    """
    Return a list of human-readable breach descriptions, empty if the
    payload is within limits.

    A missing or null metric is NOT a breach. A collector that failed on
    the edge should not manufacture a DEGRADED state -- we would be
    alerting on our own blind spot, not on the host's health.
    """
    if not payload:
        return []
    metrics = payload.get("metrics") or {}
    if not isinstance(metrics, dict):
        return []

    breaches: list[str] = []

    cpu = metrics.get("cpu_pct")
    if isinstance(cpu, (int, float)) and cpu > t.cpu_pct:
        breaches.append(f"CPU {cpu:.1f}% > {t.cpu_pct:g}%")

    mem = metrics.get("mem_used_pct")
    if isinstance(mem, (int, float)) and mem > t.mem_pct:
        breaches.append(f"RAM {mem:.1f}% > {t.mem_pct:g}%")

    for disk in metrics.get("disk") or []:
        if not isinstance(disk, dict):
            continue
        used = disk.get("used_pct")
        mount = disk.get("mount", "?")
        if isinstance(used, (int, float)) and used > t.disk_pct:
            breaches.append(f"disk {mount} {used:.1f}% > {t.disk_pct:g}%")

    for gpu in metrics.get("gpu") or []:
        if not isinstance(gpu, dict):
            continue
        used = gpu.get("vram_used_pct")
        idx = gpu.get("index", "?")
        if isinstance(used, (int, float)) and used > t.vram_pct:
            breaches.append(f"VRAM gpu{idx} {used:.1f}% > {t.vram_pct:g}%")

    return breaches


def classify(age_s: float, breaches: list[str], grace_s: float) -> str:
    """
    The classification, in priority order.

    Staleness beats everything: if no heartbeat has arrived within the
    grace period we cannot know anything about the metrics, and the last
    payload we hold is by definition out of date. DOWN wins.
    """
    if age_s > grace_s:
        return STATE_DOWN
    if breaches:
        return STATE_DEGRADED
    return STATE_OK


# --------------------------------------------------------------------------
# Escalation ladder
# --------------------------------------------------------------------------

def parse_ladder(spec: str) -> list[float]:
    """
    Parse "15m,1h,6h" into gaps in seconds: [900, 3600, 21600].

    Semantics: the first alert fires on entering the state. The next
    fires one gap later, the next after the second gap, and the final
    gap then repeats forever. So 15m,1h,6h means alerts at
    t+0, t+15m, t+1h15m, t+7h15m, t+13h15m, ...

    Accepts bare seconds ("90") and s/m/h/d suffixes.
    """
    gaps: list[float] = []
    for raw in spec.split(","):
        tok = raw.strip().lower()
        if not tok:
            continue
        mult = 1.0
        if tok[-1] in "smhd":
            mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[tok[-1]]
            tok = tok[:-1]
        try:
            value = float(tok) * mult
        except ValueError as exc:
            raise ValueError(f"bad escalation ladder entry: {raw!r}") from exc
        if value <= 0:
            raise ValueError(f"escalation ladder entries must be > 0: {raw!r}")
        gaps.append(value)
    if not gaps:
        raise ValueError("escalation ladder is empty")
    return gaps


def due_offset(elapsed_in_state_s: float, gaps: list[float]) -> float:
    """
    Given how long a site has been in its current state, return the
    offset (seconds since entering the state) of the most recent alert
    the ladder says should have been sent.

    Deriving the ladder position from elapsed-time-in-state rather than
    from a counter is what makes this restart-safe. There is no
    "alerts sent so far" column, and there does not need to be: two
    watchdog runs looking at the same row compute the same answer, so a
    watchdog killed and restarted mid-outage resumes the ladder exactly
    where it was instead of starting over and re-alerting.
    """
    if elapsed_in_state_s <= 0 or not gaps:
        return 0.0

    cumulative = 0.0
    reached = 0.0
    for gap in gaps:
        cumulative += gap
        if cumulative <= elapsed_in_state_s:
            reached = cumulative
        else:
            return reached

    # Past the end of the ladder: the final gap repeats indefinitely.
    final_gap = gaps[-1]
    extra_periods = int((elapsed_in_state_s - reached) // final_gap)
    return reached + extra_periods * final_gap


def is_alert_due(elapsed_in_state_s: float,
                 since_last_alert_s: float | None,
                 gaps: list[float],
                 epsilon_s: float = 0.5) -> bool:
    """
    Should an alert be sent for a site that is already in a non-OK state?

    epsilon_s absorbs the sub-second difference between the NOW() that
    stamped last_alert_at and the NOW() of this run, which would
    otherwise make a just-sent alert look due again.
    """
    due = due_offset(elapsed_in_state_s, gaps)
    if since_last_alert_s is None:
        # Never alerted in this state. Either we have just entered it, or
        # a previous run's send failed before it could stamp. Send.
        return True
    last_alert_offset = elapsed_in_state_s - since_last_alert_s
    return last_alert_offset < due - epsilon_s


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def fmt_duration(seconds: float | None) -> str:
    """Render a duration the way an on-call reader wants to see it."""
    if seconds is None:
        return "unknown"
    total = int(round(max(0.0, seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)
