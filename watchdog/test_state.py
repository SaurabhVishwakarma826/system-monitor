"""
Unit tests for the watchdog's decision logic.

These are the tests worth having: the escalation ladder is the one piece
whose bugs are invisible until 3am, and it is testable here in
milliseconds instead of over six real hours.

Run (from the repo root):  python3 -m pytest watchdog/test_state.py -q
"""

from __future__ import annotations

import pytest

from .state import (
    STATE_DEGRADED,
    STATE_DOWN,
    STATE_OK,
    Thresholds,
    classify,
    due_offset,
    evaluate_breaches,
    fmt_duration,
    is_alert_due,
    parse_ladder,
)

LADDER = [900.0, 3600.0, 21600.0]  # 15m, 1h, 6h


# --------------------------------------------------------------------------
# Ladder parsing
# --------------------------------------------------------------------------

def test_parse_ladder_suffixes():
    assert parse_ladder("15m,1h,6h") == [900.0, 3600.0, 21600.0]
    assert parse_ladder("30s,90") == [30.0, 90.0]
    assert parse_ladder("1d") == [86400.0]
    assert parse_ladder(" 15m , 1h ") == [900.0, 3600.0]


def test_parse_ladder_rejects_garbage():
    for bad in ("", "abc", "0", "-5m", "15x"):
        with pytest.raises(ValueError):
            parse_ladder(bad)


# --------------------------------------------------------------------------
# Ladder position
# --------------------------------------------------------------------------

@pytest.mark.parametrize("elapsed,expected", [
    (0, 0),          # just entered the state: first alert is due at 0
    (1, 0),
    (899, 0),        # not yet 15m
    (900, 900),      # 15m rung
    (4499, 900),     # not yet 15m + 1h
    (4500, 4500),    # 1h15m rung
    (4501, 4500),
    (26099, 4500),   # not yet +6h
    (26100, 26100),  # 1h15m + 6h
    (47700, 47700),  # +6h again
    (47699, 26100),
])
def test_due_offset_walks_the_ladder(elapsed, expected):
    assert due_offset(elapsed, LADDER) == expected


def test_due_offset_repeats_final_gap_indefinitely():
    # Four days into an outage we should still be on a 6h cadence, not
    # have fallen off the end of the list.
    four_days = 4 * 86400.0
    off = due_offset(four_days, LADDER)
    assert off <= four_days
    assert due_offset(four_days + 21600, LADDER) == off + 21600


# --------------------------------------------------------------------------
# Alert-due decisions -- the anti-spam property
# --------------------------------------------------------------------------

def test_first_alert_in_a_state_is_due():
    assert is_alert_due(0.0, None, LADDER) is True


def test_no_repeat_immediately_after_sending():
    # Alert sent at the moment the state was entered.
    assert is_alert_due(1.0, 1.0, LADDER) is False
    assert is_alert_due(60.0, 60.0, LADDER) is False


def test_no_repeat_every_tick_during_the_first_15_minutes():
    # This is the "exactly one DOWN email, not one per tick" guarantee.
    # Alert was sent at offset 0; walk minute by minute to 14m.
    for minute in range(1, 15):
        elapsed = minute * 60.0
        assert is_alert_due(elapsed, elapsed, LADDER) is False, minute


def test_second_alert_at_15_minutes():
    # Alert sent at offset 0, now 15m in: since_last_alert == elapsed.
    assert is_alert_due(900.0, 900.0, LADDER) is True


def test_third_alert_at_1h15m_not_at_1h():
    # Last alert was the 15m one, so since_last_alert = elapsed - 900.
    assert is_alert_due(3600.0, 3600.0 - 900.0, LADDER) is False
    assert is_alert_due(4500.0, 4500.0 - 900.0, LADDER) is True


def test_then_every_six_hours():
    # Last alert was the 1h15m one at offset 4500.
    assert is_alert_due(4500.0 + 21599, 21599.0, LADDER) is False
    assert is_alert_due(4500.0 + 21600, 21600.0, LADDER) is True


def test_watchdog_restart_mid_outage_does_not_duplicate():
    """
    Scenario 8. The watchdog is killed and restarted 5 minutes into an
    outage. It comes back with no memory, reads the row, and must NOT
    re-alert -- the ladder position is derived from the row, not from
    process state.
    """
    elapsed = 300.0          # 5m into DOWN
    since_alert = 300.0      # the DOWN alert went out on entry
    assert is_alert_due(elapsed, since_alert, LADDER) is False
    # ... and it still fires correctly at the 15m rung afterwards.
    assert is_alert_due(900.0, 900.0, LADDER) is True


def test_failed_send_is_retried_next_run():
    """
    The send failed, so last_alert_at was never stamped and arrives as
    NULL. The next run must retry rather than wait for the 15m rung.
    """
    assert is_alert_due(60.0, None, LADDER) is True


def test_epsilon_absorbs_subsecond_stamp_jitter():
    """
    last_alert_at is stamped with a NOW() evaluated a fraction of a
    second after the NOW() that produced elapsed_in_state_s, so a rung
    alert can land microseconds *before* its own rung boundary. Without
    the epsilon, the very next run would compute the rung as still
    outstanding and send a duplicate.
    """
    # 15m alert stamped at offset 899.9; we are now 0.2s later.
    assert is_alert_due(900.1, 0.2, LADDER) is False
    # A genuine 6h-later rung is still detected.
    assert is_alert_due(4500.0, 3600.0, LADDER) is True


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

def test_classify_fresh_and_clean_is_ok():
    assert classify(age_s=30, breaches=[], grace_s=300) == STATE_OK


def test_classify_stale_is_down():
    assert classify(age_s=301, breaches=[], grace_s=300) == STATE_DOWN


def test_classify_exactly_at_grace_is_not_yet_down():
    assert classify(age_s=300, breaches=[], grace_s=300) == STATE_OK


def test_classify_fresh_with_breach_is_degraded():
    assert classify(age_s=30, breaches=["disk / 95%"], grace_s=300) \
        == STATE_DEGRADED


def test_down_beats_degraded():
    # Stale data with an old breach in it is DOWN, not DEGRADED: we no
    # longer know anything current about the metrics.
    assert classify(age_s=999, breaches=["disk / 95%"], grace_s=300) \
        == STATE_DOWN


# --------------------------------------------------------------------------
# Threshold evaluation
# --------------------------------------------------------------------------

T = Thresholds()  # all 90%


def _payload(**metrics):
    return {"site_id": "calicut", "agent_version": "1.0.0",
            "metrics": metrics}


def test_healthy_payload_has_no_breaches():
    p = _payload(cpu_pct=23.4, mem_used_pct=41.0,
                 disk=[{"mount": "/", "used_pct": 44.0}],
                 gpu=[{"index": 0, "vram_used_pct": 60.0, "temp_c": 61}])
    assert evaluate_breaches(p, T) == []


def test_cpu_breach():
    assert len(evaluate_breaches(_payload(cpu_pct=95.1), T)) == 1


def test_ram_breach():
    assert "RAM" in evaluate_breaches(_payload(mem_used_pct=99.0), T)[0]


def test_disk_breach_names_the_mount():
    p = _payload(disk=[{"mount": "/", "used_pct": 50.0},
                       {"mount": "/data", "used_pct": 97.5}])
    breaches = evaluate_breaches(p, T)
    assert len(breaches) == 1
    assert "/data" in breaches[0]


def test_vram_breach_names_the_gpu():
    p = _payload(gpu=[{"index": 0, "vram_used_pct": 93.0}])
    assert "gpu0" in evaluate_breaches(p, T)[0]


def test_gpu_temperature_is_not_a_trigger():
    # Explicitly asserted: temperature is telemetry, not a threshold.
    p = _payload(gpu=[{"index": 0, "temp_c": 99.0, "vram_used_pct": 10.0}])
    assert evaluate_breaches(p, T) == []


def test_exactly_at_threshold_is_not_a_breach():
    assert evaluate_breaches(_payload(cpu_pct=90.0), T) == []
    assert evaluate_breaches(_payload(cpu_pct=90.1), T) != []


def test_null_metrics_are_not_breaches():
    """
    A collector that failed on the edge sends null. That is a blind spot,
    not a resource problem, and must not manufacture a DEGRADED alert.
    """
    p = _payload(cpu_pct=None, mem_used_pct=None,
                 disk=[{"mount": "/", "used_pct": None, "error": "boom"}],
                 gpu=[])
    assert evaluate_breaches(p, T) == []


def test_missing_and_malformed_payloads_are_survivable():
    assert evaluate_breaches(None, T) == []
    assert evaluate_breaches({}, T) == []
    assert evaluate_breaches({"metrics": None}, T) == []
    assert evaluate_breaches({"metrics": "not-a-dict"}, T) == []
    assert evaluate_breaches({"metrics": {"disk": ["not-a-dict"]}}, T) == []
    assert evaluate_breaches({"metrics": {"gpu": [None]}}, T) == []


def test_multiple_breaches_are_all_reported():
    p = _payload(cpu_pct=95.0, mem_used_pct=95.0,
                 disk=[{"mount": "/", "used_pct": 95.0}],
                 gpu=[{"index": 0, "vram_used_pct": 95.0}])
    assert len(evaluate_breaches(p, T)) == 4


def test_thresholds_are_configurable():
    lenient = Thresholds(cpu_pct=99.0)
    assert evaluate_breaches(_payload(cpu_pct=95.0), lenient) == []
    strict = Thresholds(disk_pct=1.0)
    assert evaluate_breaches(
        _payload(disk=[{"mount": "/", "used_pct": 44.0}]), strict) != []


# --------------------------------------------------------------------------
# Duration formatting (it goes in email subject lines)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("seconds,expected", [
    (0, "0s"),
    (45, "45s"),
    (60, "1m 0s"),
    (305, "5m 5s"),
    (3600, "1h 0m 0s"),
    (4500, "1h 15m 0s"),
    (90061, "1d 1h 1m 1s"),
])
def test_fmt_duration(seconds, expected):
    assert fmt_duration(seconds) == expected


def test_fmt_duration_handles_none_and_negative():
    assert fmt_duration(None) == "unknown"
    assert fmt_duration(-5) == "0s"
