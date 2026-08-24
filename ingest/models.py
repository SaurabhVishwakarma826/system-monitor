"""
Pydantic models for the heartbeat payload.

Validation policy, deliberately chosen:

  * The top-level object is strict (extra="forbid"). Only site_id,
    agent_version and metrics are accepted. This is what makes it
    impossible for a client to smuggle in its own timestamp and have it
    silently believed -- a body carrying "timestamp" gets a 422.

  * The metrics sub-objects are permissive (extra="allow"). Telemetry
    should be able to grow without a lockstep deploy of edge and cloud:
    a newer agent that reports, say, fan RPM must not start 422-ing
    against an older ingest. The extra keys land in the JSONB payload
    and are simply ignored by the watchdog until it learns about them.

  * Numeric fields are bounded where a bound is physically meaningful
    (percentages 0..100) and nullable everywhere, because a collector
    that failed on the edge reports null rather than costing us the beat.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

Pct = Field(default=None, ge=0, le=100)


class DiskMetric(BaseModel):
    model_config = ConfigDict(extra="allow")

    mount: str = Field(min_length=1, max_length=512)
    used_pct: float | None = Pct
    total_gb: float | None = Field(default=None, ge=0)
    avail_gb: float | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=512)


class GpuMetric(BaseModel):
    model_config = ConfigDict(extra="allow")

    index: int | None = Field(default=None, ge=0)
    name: str | None = Field(default=None, max_length=128)
    temp_c: float | None = Field(default=None, ge=-50, le=200)
    util_pct: float | None = Pct
    vram_total_mb: float | None = Field(default=None, ge=0)
    vram_used_mb: float | None = Field(default=None, ge=0)
    vram_used_pct: float | None = Pct


class Metrics(BaseModel):
    model_config = ConfigDict(extra="allow")

    uptime_s: float | None = Field(default=None, ge=0)
    load_avg: list[float] | None = Field(default=None, max_length=3)
    cpu_pct: float | None = Pct
    mem_total_mb: float | None = Field(default=None, ge=0)
    mem_used_mb: float | None = Field(default=None, ge=0)
    mem_used_pct: float | None = Pct
    swap_used_pct: float | None = Pct
    disk: list[DiskMetric] = Field(default_factory=list, max_length=32)
    gpu: list[GpuMetric] = Field(default_factory=list, max_length=16)


class Heartbeat(BaseModel):
    # Strict: unknown top-level keys are a client bug or an attempt to
    # supply a timestamp. Either way, 422 rather than write garbage.
    model_config = ConfigDict(extra="forbid")

    site_id: str = Field(
        min_length=1,
        max_length=64,
        # Lowercase slug. site_id is a primary key and appears in email
        # subjects; constraining it keeps both predictable.
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
    )
    agent_version: str = Field(min_length=1, max_length=32)
    metrics: Metrics
