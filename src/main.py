"""
Cloud Functions 2nd gen entry points for GCP deployment.

    handle_webhook  — Receives Pub/Sub push from Eventarc, classifies email
    handle_feedback — Receives human corrections via POST

Import-path note
----------------
Terraform's `archive_file` datasource zips the *contents* of `src/` directly
(source_dir = "...src"), so at runtime the zip root contains:

    classifier/   adapters/   feedback/   observability/   router/

The rest of the codebase uses `from src.xxx import` (natural for local dev
where `src/` is a sub-directory under the project root).  Cloud Functions
adds the zip root to sys.path, so there is no `src` package unless we
create one.  `src_alias.register` does that for every entry point.
"""
from __future__ import annotations

import base64
import json
import logging
import os

from src_alias import register

# ── Make 'from src.xxx import' work in the deployed package (see src_alias.py) ──
register(
    "classifier",
    "classifier.models",
    "observability",
    "observability.tracing",
    "classifier.handler",
    "adapters",
    "adapters.gcp_vertex",
    "feedback",
    "feedback.store",
    "feedback.handler",
)

# ── Application imports (all module objects now canonical) ────────────────────
from adapters.gcp_vertex import VertexAIAdapter
from classifier.handler import LLMInvocationError, classify
from classifier.models import EmailMessage
from feedback.handler import (
    FeedbackAuthError,
    FeedbackValidationError,
    handle_feedback_request,
)
from observability.tracing import flush as _otel_flush

logger = logging.getLogger(__name__)

# Singleton adapter — reused across warm invocations
_adapter = VertexAIAdapter()


# ── Firestore helper ──────────────────────────────────────────────────────────

def _save_to_firestore(record) -> None:
    """Persist a ClassificationRecord to Firestore classifications collection."""
    from google.cloud import firestore

    project  = os.environ.get("GOOGLE_CLOUD_PROJECT")
    database = os.environ.get("FIRESTORE_DATABASE", "(default)")

    db = firestore.Client(project=project, database=database)

    # Convert Pydantic model to a plain dict via JSON round-trip so that
    # enum values become strings and nested models become dicts.
    doc = json.loads(record.model_dump_json())

    db.collection("classifications").document(record.record_id).set(doc)
    logger.debug("Firestore write complete — record_id=%s", record.record_id)


# ── Webhook handler ───────────────────────────────────────────────────────────

def handle_webhook(request):
    """
    Cloud Functions 2nd gen HTTP handler — classifier.

    Accepts Pub/Sub push envelopes delivered by Eventarc from the Gmail Watch
    topic.  Also accepts direct test POSTs where the base64 `data` field
    contains a full EmailMessage JSON (used by the smoke test in GCP-DEPLOY.md).

    Response codes:
        200 — classified and stored successfully
        202 — classified but Firestore write failed (classification not lost in logs)
        400 — malformed request
        405 — wrong HTTP method
        500 — classification schema error
        502 — LLM invocation failed
    """
    if request.method != "POST":
        return ({"error": "Method Not Allowed"}, 405)

    try:
        body = request.get_json(force=True, silent=True) or {}
    except Exception:
        logger.exception("Failed to read the request body")
        return ({"error": "Invalid JSON body"}, 400)

    # ── Unwrap Pub/Sub push envelope ──────────────────────────────────────────
    message  = body.get("message", {})
    raw_data = message.get("data", "")
    if not raw_data:
        logger.error("Missing message.data in Pub/Sub envelope")
        _otel_flush()
        return ({"error": "Missing message.data"}, 400)

    try:
        decoded = base64.b64decode(raw_data).decode("utf-8")
        data    = json.loads(decoded)
    except Exception:
        logger.exception("Failed to decode message.data")
        _otel_flush()
        return ({"error": "Invalid base64/JSON in message.data"}, 400)

    # ── Real Gmail Watch push: historyId only, no email content ──────────────
    # Gmail Watch does NOT push email content — only a historyId notification.
    # A future iteration will call the Gmail API to fetch the message.
    # For now we ack immediately so Pub/Sub does not retry.
    if "historyId" in data and "messageId" not in data:
        logger.info(
            "Gmail Watch notification received (historyId=%s) — "
            "full Gmail API fetch not yet implemented; acking.",
            data.get("historyId"),
        )
        _otel_flush()
        return ({"status": "acked", "reason": "historyId_not_yet_fetched"}, 200)

    # ── Build EmailMessage from test / direct payload ─────────────────────────
    try:
        email = EmailMessage(
            message_id   = data.get("messageId", "unknown"),
            from_address = data.get("fromAddress", "unknown@example.com"),
            from_name    = data.get("fromName") or None,
            to_address   = data.get("toAddress") or "",
            subject      = data.get("subject")   or "",
            body_text    = data.get("bodyText")   or "",
            received_at  = data.get("receivedAt") or "",
            source       = data.get("source")     or "gcp_pubsub",
        )
    except Exception as exc:
        logger.exception("Failed to build EmailMessage")
        _otel_flush()
        return ({"error": f"Invalid email payload: {exc}"}, 400)

    # ── Classify ──────────────────────────────────────────────────────────────
    try:
        record = classify(email, _adapter)
    except LLMInvocationError as exc:
        logger.error("LLM invocation failed: %s", exc)
        _otel_flush()
        return ({"error": "LLM invocation failed"}, 502)
    except ValueError as exc:
        logger.error("Classification schema error: %s", exc)
        _otel_flush()
        return ({"error": "Classification failed"}, 500)

    # ── Persist ───────────────────────────────────────────────────────────────
    try:
        _save_to_firestore(record)
    except Exception:
        # Storage failure is recoverable — logs have the full record.
        # Return 202 so the caller knows classification succeeded.
        logger.exception("Firestore write failed (record still logged)")
        _otel_flush()
        return ({"status": "classified_not_stored", "record_id": record.record_id}, 202)

    logger.info(
        "Classification complete",
        extra={
            "record_id":  record.record_id,
            "intent":     record.result.intent.value,
            "urgency":    record.result.urgency.value,
            "confidence": record.result.confidence,
            "cloud":      record.cloud,
            "model_id":   record.model_id,
            "latency_ms": record.latency_ms,
        },
    )
    _otel_flush()
    return ({"status": "ok", "record_id": record.record_id}, 200)


# ── Feedback handler ──────────────────────────────────────────────────────────

def handle_feedback(request):
    """
    Cloud Functions 2nd gen HTTP handler — human correction webhook.

    Expects POST with:
        Header: X-Webhook-Signature: sha256=<hex>
        Body:   {"record_id": "...", "corrected_intent": "...", "reviewer": "..."}

    Response codes:
        200 — correction accepted
        401 — missing or invalid signature
        405 — wrong HTTP method
        422 — missing or invalid fields
        500 — internal error
    """
    # Cloud Run V2 throttles CPU between requests, so the BatchSpanProcessor
    # background thread can't drain on its own. Wrap every return path in
    # try/finally to guarantee force_flush() runs before the container freezes.
    try:
        if request.method != "POST":
            return ({"error": "Method Not Allowed"}, 405)

        signature = request.headers.get("X-Webhook-Signature")
        body      = request.get_data()

        try:
            result = handle_feedback_request(body=body, signature_header=signature)
            return (result, 200)
        except FeedbackAuthError as exc:
            logger.warning("Feedback auth failure: %s", exc)
            return ({"error": "Unauthorized"}, 401)
        except FeedbackValidationError as exc:
            logger.warning("Feedback validation failure: %s", exc)
            return ({"error": str(exc)}, 422)
        except KeyError as exc:
            logger.warning("Feedback record not found: %s", exc)
            return ({"error": f"Record not found: {exc}"}, 404)
        except Exception:
            logger.exception("Feedback handler error")
            return ({"error": "Internal server error"}, 500)
    finally:
        _otel_flush()
