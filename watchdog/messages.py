"""
Alert text. Kept separate from the state machine so wording can change
without anyone having to re-reason about the escalation ladder.

Every subject line leads with the state and the site, because that is
what shows up in a phone notification at 3am.
"""

from __future__ import annotations

from typing import Any

from .state import STATE_DOWN, fmt_duration


def _metrics_block(payload: dict[str, Any] | None) -> str:
    """Render the last known telemetry as an indented block."""
    if not payload:
        return "  (no payload on record)"
    metrics = payload.get("metrics") or {}
    if not isinstance(metrics, dict):
        return "  (payload has no metrics object)"

    lines: list[str] = []
    agent_version = payload.get("agent_version")
    if agent_version:
        lines.append(f"  agent_version : {agent_version}")
    if metrics.get("uptime_s") is not None:
        lines.append(f"  host uptime   : {fmt_duration(metrics['uptime_s'])}")
    if metrics.get("cpu_pct") is not None:
        lines.append(f"  cpu           : {metrics['cpu_pct']}%")
    if metrics.get("load_avg"):
        loads = ", ".join(str(v) for v in metrics["load_avg"])
        lines.append(f"  load avg      : {loads}")
    if metrics.get("mem_used_pct") is not None:
        used = metrics.get("mem_used_mb")
        total = metrics.get("mem_total_mb")
        detail = f" ({used:.0f} / {total:.0f} MB)" if used and total else ""
        lines.append(f"  ram           : {metrics['mem_used_pct']}%{detail}")
    if metrics.get("swap_used_pct") is not None:
        lines.append(f"  swap          : {metrics['swap_used_pct']}%")
    for disk in metrics.get("disk") or []:
        if isinstance(disk, dict):
            avail = disk.get("avail_gb")
            detail = f" ({avail} GB free)" if avail is not None else ""
            lines.append(
                f"  disk {disk.get('mount', '?'):<9}: "
                f"{disk.get('used_pct')}%{detail}"
            )
    for gpu in metrics.get("gpu") or []:
        if isinstance(gpu, dict):
            lines.append(
                f"  gpu{gpu.get('index', '?')}          : "
                f"{gpu.get('name', 'unknown')} | "
                f"util {gpu.get('util_pct')}% | "
                f"vram {gpu.get('vram_used_pct')}% "
                f"({gpu.get('vram_used_mb')} / {gpu.get('vram_total_mb')} MB) | "
                f"{gpu.get('temp_c')}C"
            )
    if not metrics.get("gpu"):
        lines.append("  gpu           : none reported "
                     "(nvidia-smi missing or failed on the edge host)")
    return "\n".join(lines) if lines else "  (no metrics reported)"


def _footer(site_id: str, grace_s: float, ladder_spec: str) -> str:
    return (
        "\n"
        "-- \n"
        f"hb-watchdog | site={site_id} | grace={grace_s:g}s | "
        f"ladder={ladder_spec}\n"
        "Re-alerts follow the ladder, not the check interval. Silence from\n"
        "this monitor is not proof of health -- see the 'nothing watches the\n"
        "watchdog' section of DEPLOYMENT.md.\n"
    )


def down_alert(site_id: str, age_s: float, elapsed_in_state_s: float,
               is_escalation: bool, payload: dict[str, Any] | None,
               grace_s: float, ladder_spec: str,
               last_seen_at_iso: str, prefix: str) -> tuple[str, str]:
    label = "STILL DOWN" if is_escalation else "DOWN"
    subject = (f"{prefix} {label}: {site_id} - no heartbeat for "
               f"{fmt_duration(age_s)}")
    body = f"""Site {site_id} is DOWN.

No heartbeat has been received for {fmt_duration(age_s)}.
Last heartbeat received at : {last_seen_at_iso or 'never'}
DOWN state entered         : {fmt_duration(elapsed_in_state_s)} ago
Grace period               : {grace_s:g}s

WHAT THIS MEANS
  The heartbeat agent on this host has stopped reporting. Exactly one of
  the following is true:
    1. the host is powered off, crashed, or rebooting
    2. the host has lost its internet connection
    3. the hb-agent process itself is dead or misconfigured
    4. the cloud ingest endpoint is unreachable or rejecting writes

  This alert does NOT distinguish between them, and cannot -- the whole
  design is that silence is the signal. Check the link first, it is the
  most common cause on a consumer connection.

LAST KNOWN STATE (from the final heartbeat before the silence)
{_metrics_block(payload)}
{_footer(site_id, grace_s, ladder_spec)}"""
    return subject, body


def degraded_alert(site_id: str, breaches: list[str], is_escalation: bool,
                   elapsed_in_state_s: float, payload: dict[str, Any] | None,
                   grace_s: float, ladder_spec: str,
                   prefix: str) -> tuple[str, str]:
    label = "STILL DEGRADED" if is_escalation else "DEGRADED"
    headline = breaches[0] if breaches else "threshold breach"
    if len(breaches) > 1:
        headline += f" (+{len(breaches) - 1} more)"
    subject = f"{prefix} {label}: {site_id} - {headline}"
    breach_lines = "\n".join(f"  - {b}" for b in breaches) or "  - (none)"
    body = f"""Site {site_id} is DEGRADED.

The host is alive and heartbeating normally, but one or more resource
thresholds are breached:

{breach_lines}

DEGRADED state entered : {fmt_duration(elapsed_in_state_s)} ago

WHAT THIS MEANS
  This is not an outage. The heartbeat is arriving, so the host is up
  and online. A resource is running out. Disk is the one that turns
  into a real outage if ignored.

CURRENT STATE
{_metrics_block(payload)}
{_footer(site_id, grace_s, ladder_spec)}"""
    return subject, body


def recovery_alert(site_id: str, previous_state: str,
                   outage_duration_s: float, age_s: float,
                   payload: dict[str, Any] | None, grace_s: float,
                   ladder_spec: str, prefix: str) -> tuple[str, str]:
    was = "outage" if previous_state == STATE_DOWN else "degradation"
    subject = (f"{prefix} RECOVERED: {site_id} - back after "
               f"{fmt_duration(outage_duration_s)}")
    detection_note = ""
    if previous_state == STATE_DOWN:
        detection_note = (
            f"\n  Note: the true silence began up to the grace period "
            f"({grace_s:g}s) before\n"
            f"  the DOWN state was entered, so the real dark window is "
            f"roughly\n  {fmt_duration(outage_duration_s + grace_s)}."
        )
    body = f"""Site {site_id} has RECOVERED.

Previous state      : {previous_state}
{was.capitalize()} duration    : {fmt_duration(outage_duration_s)}
Newest heartbeat    : {fmt_duration(age_s)} ago{detection_note}

CURRENT STATE
{_metrics_block(payload)}
{_footer(site_id, grace_s, ladder_spec)}"""
    return subject, body


def down_to_degraded_alert(site_id: str, outage_duration_s: float,
                           breaches: list[str],
                           payload: dict[str, Any] | None, grace_s: float,
                           ladder_spec: str, prefix: str) -> tuple[str, str]:
    headline = breaches[0] if breaches else "threshold breach"
    subject = (f"{prefix} DEGRADED: {site_id} - heartbeat back after "
               f"{fmt_duration(outage_duration_s)} but {headline}")
    breach_lines = "\n".join(f"  - {b}" for b in breaches) or "  - (none)"
    body = f"""Site {site_id} is heartbeating again, but is DEGRADED.

The outage has ended. Duration: {fmt_duration(outage_duration_s)}.
However, the first heartbeats back are breaching thresholds:

{breach_lines}

This is a common shape after an unclean reboot -- for example a disk
filled by logs written during the outage.

CURRENT STATE
{_metrics_block(payload)}
{_footer(site_id, grace_s, ladder_spec)}"""
    return subject, body


def db_unreachable_alert(error: str, consecutive: int, prefix: str,
                         ) -> tuple[str, str]:
    """
    The watchdog's own failure. Worded so nobody mistakes it for a site
    outage: we are explicitly NOT claiming anything about any site.
    """
    subject = f"{prefix} WATCHDOG BLIND: cannot reach the database"
    body = f"""hb-watchdog cannot connect to its database.

Error                  : {error}
Consecutive failures   : {consecutive}

THIS IS NOT A SITE OUTAGE ALERT.

  No site has been reported down. The watchdog cannot read
  site_heartbeat at all, so it does not know the state of any site and
  is deliberately not guessing. Treating an unreadable table as
  "every site is down" would page someone for a database problem using
  the wrong words and the wrong runbook.

WHILE THIS PERSISTS
  * Site outages are NOT being detected. This monitor is blind.
  * hb-ingest is probably also failing to write heartbeats (it returns
    503 in that case), so heartbeat data for this window will be lost.
  * The edge agent is unaffected and will keep trying every tick. No
    data is queued on the edge; heartbeats during this window are gone.

CHECK
  1. Is the Postgres pod running and accepting connections?
  2. Do the credentials in the hb-db Secret still work?
  3. Is a NetworkPolicy or DNS change blocking the watchdog's namespace?

{_footer('n/a', 0, 'n/a')}"""
    return subject, body


def db_recovered_alert(outage_duration_s: float | None,
                       prefix: str) -> tuple[str, str]:
    subject = f"{prefix} WATCHDOG OK: database reachable again"
    body = f"""hb-watchdog can reach its database again.

Blind window : {fmt_duration(outage_duration_s)}

Site monitoring has resumed. Any site outage that started and ended
entirely within the blind window was not detected and produced no
alert. Check site_heartbeat_history for gaps if that matters.
{_footer('n/a', 0, 'n/a')}"""
    return subject, body
