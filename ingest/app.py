"""
hb-ingest — cloud-side heartbeat receiver.

One route that matters: POST /v1/heartbeat.

This is a separate Deployment and Service from the existing Flask API,
on purpose and per requirement. No route is added to that API, no shared
process, no shared image, no shared credentials. The two can be
deployed, restarted, and rolled back independently.

Ordering inside the request is a security property, not an accident:
authenticate, then validate, then write. A bad token never reaches the
schema check, and a malformed body never reaches the database. Both
failure paths are side-effect free -- last_seen_at is untouched, so a
broken or hostile client cannot keep a dead site looking alive.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import sys
import time
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from . import db
from .models import Heartbeat

SERVICE_VERSION = "1.0.0"


# --------------------------------------------------------------------------
# Structured logging to stdout. The cluster's log collector picks it up.
# --------------------------------------------------------------------------

class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname.lower(),
            "component": "hb-ingest",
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


def _build_logger() -> logging.Logger:
    logger = logging.getLogger("hb_ingest")
    logger.setLevel(os.environ.get("HB_LOG_LEVEL", "INFO").upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.handlers = [handler]
    logger.propagate = False
    return logger


log = _build_logger()


def logf(level: str, event: str, **fields: Any) -> None:
    getattr(log, level)(event, extra={"fields": fields})


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------

def _expected_token() -> str:
    """
    Read the token at call time rather than caching it at import. A
    Secret updated in place is re-read on the next request, so token
    rotation does not strictly require a pod restart.
    """
    token = os.environ.get("HB_INGEST_TOKEN", "")
    if not token:
        # Fail closed. An empty expected token must never mean
        # "accept anything" -- that would be an open write endpoint.
        logf("error", "no_token_configured",
             detail="HB_INGEST_TOKEN is empty; rejecting all requests")
    return token


async def require_bearer_token(
    request: Request,
    authorization: str | None = Header(default=None),
) -> None:
    expected = _expected_token()
    presented = ""
    if authorization and authorization.lower().startswith("bearer "):
        presented = authorization[7:].strip()

    # compare_digest even when expected is empty, so the failure path
    # costs the same regardless of how the header was malformed.
    ok = bool(expected) and bool(presented) and hmac.compare_digest(
        presented, expected
    )
    if not ok:
        logf("warn", "auth_rejected",
             client=request.client.host if request.client else None,
             had_header=authorization is not None,
             reason="missing_or_bad_bearer_token")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------

app = FastAPI(
    title="hb-ingest",
    version=SERVICE_VERSION,
    docs_url=os.environ.get("HB_DOCS_URL") or None,
    redoc_url=None,
    openapi_url=os.environ.get("HB_OPENAPI_URL") or None,
)


@app.post("/v1/heartbeat", status_code=status.HTTP_202_ACCEPTED,
          dependencies=[Depends(require_bearer_token)])
async def heartbeat(hb: Heartbeat, request: Request) -> dict[str, Any]:
    """
    Record one heartbeat.

    Returns 202: the beat is recorded, and there is nothing for the
    client to do with the result. The agent does not read this body.
    """
    # model_dump() rather than the raw request body: what gets stored is
    # what passed validation, including any extra telemetry keys the
    # metrics models were permissive about.
    payload = hb.model_dump(mode="json")
    try:
        stamped = db.record_heartbeat(hb.site_id, payload)
    except Exception as exc:  # noqa: BLE001
        # A database failure is a 503, not a 500: it is transient and
        # retryable, and the agent's next tick is the retry. We do NOT
        # want the agent treating this as fatal.
        logf("error", "db_write_failed", site_id=hb.site_id,
             error=str(exc), error_type=type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="database unavailable",
        ) from exc

    logf("info", "heartbeat_recorded", site_id=hb.site_id,
         agent_version=hb.agent_version, last_seen_at=stamped,
         client=request.client.host if request.client else None)
    return {"status": "recorded", "site_id": hb.site_id,
            "last_seen_at": stamped}


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """
    Liveness only. Deliberately does NOT touch the database.

    If this probe checked Postgres, a database blip would restart every
    ingest pod, and a database outage would put them in CrashLoopBackOff
    -- so when Postgres came back there would be no ingest left running
    to receive the heartbeats. Liveness answers "is this process
    wedged", nothing more. Use /readyz for dependency health.
    """
    return {"status": "ok", "version": SERVICE_VERSION}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    """
    Readiness: can this pod actually serve? Safe to wire to a
    readinessProbe (which removes the pod from the Service) but NOT to a
    livenessProbe (which kills it).
    """
    try:
        db.ping()
    except Exception as exc:  # noqa: BLE001
        logf("warn", "readyz_db_unreachable", error=str(exc))
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "degraded", "db": "unreachable"},
        )
    return JSONResponse(content={"status": "ok", "db": "ok"})


@app.on_event("startup")
async def _startup() -> None:
    # Log the config surface at boot, with the token's presence but
    # never its value.
    logf("info", "starting", version=SERVICE_VERSION,
         token_configured=bool(os.environ.get("HB_INGEST_TOKEN")),
         db_host=os.environ.get("HB_DB_HOST", "192.168.1.124"),
         db_name=os.environ.get("HB_DB_NAME", "production_clone"),
         db_password_configured=bool(os.environ.get("HB_DB_PASSWORD")))
