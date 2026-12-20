"""
AWS Lambda entry point — feedback function.

Handles API Gateway v2 (HTTP API) proxy events.

    POST /feedback  — accepts a human correction, validates the HMAC-SHA256
                      signature, and updates the DynamoDB feedback record.

Import-path note
----------------
See src_alias.py.
"""
from __future__ import annotations

import json
import logging

from src_alias import register

# ── Make 'from src.xxx import' work in the deployed package (see src_alias.py) ──
register(
    "classifier",
    "classifier.models",
    "observability",
    "observability.tracing",
    "feedback",
    "feedback.store",
    "feedback.handler",
)

# ── Application imports ────────────────────────────────────────────────────────
from feedback.handler import (
    FeedbackAuthError,
    FeedbackValidationError,
    handle_feedback_request,
)
from observability.tracing import flush as _otel_flush

logger = logging.getLogger(__name__)


# ── API Gateway response helper ────────────────────────────────────────────────

def _response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers":    {"Content-Type": "application/json"},
        "body":       json.dumps(body),
    }


# ── Lambda handler ─────────────────────────────────────────────────────────────

def handler(event: dict, context) -> dict:
    """
    API Gateway v2 HTTP proxy Lambda handler — feedback.

    Accepts a JSON body with a human correction and validates the HMAC-SHA256
    signature from the X-Webhook-Signature header.

    Expected request body::

        {
            "record_id":        "<uuid>",
            "corrected_intent": "<intent_value>",
            "reviewer":         "<name>"
        }

    Expected header::

        X-Webhook-Signature: sha256=<hex_digest>

    where the digest is HMAC-SHA256(FEEDBACK_WEBHOOK_SECRET, raw_body_bytes).

    Response codes:
        200 — correction accepted
        400 — malformed request body
        401 — missing or invalid signature
        404 — record_id not found in DynamoDB
        405 — wrong HTTP method
        422 — missing or invalid fields
        500 — internal error
    """
    method = (
        event.get("requestContext", {})
             .get("http", {})
             .get("method", "")
             .upper()
    )
    if method and method != "POST":
        return _response(405, {"error": "Method Not Allowed"})

    # Decode body
    raw_body = event.get("body", "") or ""
    if event.get("isBase64Encoded"):
        import base64
        raw_body = base64.b64decode(raw_body).decode("utf-8")

    if not raw_body:
        return _response(400, {"error": "Empty request body"})

    # Signature from API Gateway v2 headers (lowercase keys)
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    signature = headers.get("x-webhook-signature")

    try:
        result = handle_feedback_request(
            body=raw_body.encode("utf-8"),
            signature_header=signature,
        )
        _otel_flush()
        return _response(200, result)

    except FeedbackAuthError as exc:
        logger.warning("Feedback auth failure: %s", exc)
        _otel_flush()
        return _response(401, {"error": "Unauthorized"})

    except FeedbackValidationError as exc:
        logger.warning("Feedback validation failure: %s", exc)
        _otel_flush()
        return _response(422, {"error": str(exc)})

    except KeyError as exc:
        # Raised by _write_dynamodb when record_id not found (P4)
        logger.warning("Feedback record not found: %s", exc)
        _otel_flush()
        return _response(404, {"error": f"Record not found: {exc}"})

    except Exception:
        logger.exception("Feedback handler error")
        _otel_flush()
        return _response(500, {"error": "Internal server error"})
