"""Feedback webhook: the application sends back each OCR record a user has approved.

POST /api/v1/feedback
    Header  ACCESS-TOKEN: <HS256 JWT signed with SIGCARE_FEEDBACK_JWT_SECRET>
            claims: exp (required), iat (required), code (optional unique id), iss (if configured)
    Body    the approved output, as SigCare delivered it: one prescription record, a job
            result ({"job_id", "results": [...]}) or a list of either (up to
            SIGCARE_FEEDBACK_MAX_BATCH prescriptions per call)
GET  /api/v1/feedback/{feedback_id}    processing outcome of one feedback (no patient data)

Contract: docs/FEEDBACK_WEBHOOK.md. Off unless SIGCARE_FEEDBACK_ENABLED=true and the
template repository is on (SIGCARE_TEMPLATES_ENABLED=true).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from prescription_ocr.templates import get_engine
from prescription_ocr.templates.config import FeedbackConfig
from prescription_ocr.templates.feedback import (ExtractionNotFound, FeedbackService, FeedbackValidationError,
                                                 split_payload)

from .observability import emit_metric

LOG = logging.getLogger("sigcare_quality.feedback_api")
MAX_BODY_BYTES = 2 * 1024 * 1024

router = APIRouter(tags=["feedback"])

_seen_codes: dict[str, float] = {}
_seen_lock = threading.Lock()


def _config() -> FeedbackConfig:
    return FeedbackConfig.from_env()


def _service() -> FeedbackService:
    engine = get_engine()
    if engine is None:
        raise HTTPException(status_code=503, detail="Template repository is disabled (SIGCARE_TEMPLATES_ENABLED).")
    return FeedbackService(engine)


def verify_token(token: str | None, cfg: FeedbackConfig, now: float | None = None) -> dict[str, Any]:
    """Validate the caller's JWT; raises HTTPException(401) with a short reason."""
    if not token:
        raise HTTPException(status_code=401, detail=f"Missing {cfg.token_header} header.")
    try:
        claims = jwt.decode(token, cfg.jwt_secret, algorithms=["HS256"],
                            options={"require": ["exp", "iat"]},
                            issuer=cfg.issuer or None, leeway=30)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired.")
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid token: {type(exc).__name__}.")
    now = time.time() if now is None else now
    if int(claims["exp"]) - int(claims["iat"]) > cfg.max_token_lifetime_seconds:
        raise HTTPException(status_code=401, detail="Token lifetime too long.")
    if int(claims["iat"]) > now + 30:
        raise HTTPException(status_code=401, detail="Token issued in the future.")
    code = claims.get("code")
    if code:
        with _seen_lock:
            for old in [c for c, exp in _seen_codes.items() if exp < now]:
                _seen_codes.pop(old, None)
            if code in _seen_codes:
                raise HTTPException(status_code=401, detail="Token already used.")
            _seen_codes[str(code)] = float(claims["exp"]) + 30
    return claims


def _process(service: FeedbackService, item: Any) -> tuple[int, dict]:
    fid = item.get("feedback_id") if isinstance(item, dict) else None
    try:
        result = service.submit(item, source="webhook")
        emit_metric("FeedbackAccepted" if result["status"] == "accepted" else "FeedbackDuplicate")
        if result.get("effect") in ("remap_requested", "correction_collected"):
            emit_metric("TemplateCorrections")
        return 200, result
    except FeedbackValidationError as exc:
        emit_metric("FeedbackRejected")
        return 400, {"feedback_id": fid, "status": "rejected", "errors": exc.errors}
    except ExtractionNotFound as exc:
        emit_metric("FeedbackRejected")
        return 404, {"feedback_id": fid, "status": "rejected", "errors": [str(exc)]}


@router.post("/api/v1/feedback")
async def receive_feedback(request: Request) -> JSONResponse:
    cfg = _config()
    if not cfg.enabled:
        raise HTTPException(status_code=503, detail="Feedback webhook is disabled (SIGCARE_FEEDBACK_ENABLED).")
    if len(cfg.jwt_secret) < 32:
        LOG.error("SIGCARE_FEEDBACK_JWT_SECRET is missing or shorter than 32 characters")
        raise HTTPException(status_code=503, detail="Feedback webhook is not configured.")
    verify_token(request.headers.get(cfg.token_header), cfg)

    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Body too large.")
    try:
        data = json.loads(body or b"null")
    except ValueError:
        raise HTTPException(status_code=400, detail="Body is not valid JSON.")
    service = _service()

    items = split_payload(data)
    single = isinstance(data, dict) and not isinstance(data.get("results"), list) \
        and not isinstance(data.get("feedback"), list)
    if single and len(items) == 1:
        code, result = _process(service, items[0])
        return JSONResponse(status_code=code, content=result)
    if not items:
        raise HTTPException(status_code=400, detail="No approved prescription records in the body.")
    if len(items) > cfg.max_batch:
        raise HTTPException(status_code=413, detail=f"At most {cfg.max_batch} prescriptions per call.")
    results = [_process(service, item)[1] for item in items]
    summary = {s: sum(r["status"] == s for r in results) for s in ("accepted", "duplicate", "rejected")}
    LOG.info("Feedback batch of %d: %s", len(results), summary)
    return JSONResponse(status_code=207, content={"summary": summary, "results": results})


@router.get("/api/v1/feedback/{feedback_id}")
def feedback_status(feedback_id: str, request: Request) -> dict[str, Any]:
    cfg = _config()
    if not cfg.enabled:
        raise HTTPException(status_code=503, detail="Feedback webhook is disabled (SIGCARE_FEEDBACK_ENABLED).")
    verify_token(request.headers.get(cfg.token_header), cfg)
    item = _service().get_feedback(feedback_id)
    if not item:
        raise HTTPException(status_code=404, detail="Unknown feedback_id.")
    service = _service()
    remap = service.store.get(f"REMAP#{feedback_id}", "QUEUE") or {}
    out = {key: item.get(key) for key in ("feedback_id", "extraction_id", "prescription_number", "file_name",
                                          "extraction_date", "received_at", "outcome", "effect",
                                          "template_id", "template_version", "change_counts")} | {
        "relearning": remap.get("state", "queued" if remap else None),
        "relearning_result": remap.get("result")}
    # Feedback collected in a new template's review window: where the window and its retraining stand.
    window = service.engine.window(item["template_id"]) if item.get("review_window") else None
    if window and int(window.get("window_no") or 0) == int(item["review_window"]):
        summary = service.window_summary(window)
        out["review_window"] = summary
        out["relearning"] = None if summary["retraining"] == "not_needed" else summary["retraining"]
        out["relearning_result"] = window.get("last_retrain")
    return out
