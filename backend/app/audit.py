"""Structured JSON audit logging for security-relevant ShadowCast events.

Never logs API tokens, Authorization headers, cookies, passwords, or request bodies.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from .config import AUDIT_LOG_FILE

_SENSITIVE_KEY_RE = re.compile(r"(token|authorization|password|secret|cookie|api[_-]?key|credential)", re.IGNORECASE)

audit_logger = logging.getLogger("shadowcast.audit")
if not audit_logger.handlers:
    audit_logger.setLevel(logging.INFO)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(logging.Formatter("%(message)s"))
    audit_logger.addHandler(stream_handler)
    if AUDIT_LOG_FILE:
        file_handler = logging.FileHandler(AUDIT_LOG_FILE)
        file_handler.setFormatter(logging.Formatter("%(message)s"))
        audit_logger.addHandler(file_handler)
    audit_logger.propagate = False


def redact(value: Any) -> Any:
    """Recursively redact values under sensitive keys."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                sanitized[str(k)] = "[REDACTED]"
            else:
                sanitized[str(k)] = redact(v)
        return sanitized
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def emit_audit_event(
    event: str,
    *,
    outcome: str = "success",
    actor: str = "admin-token",
    resource: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "outcome": outcome,
        "actor": actor,
    }
    if resource:
        record["resource"] = resource
    if details:
        record["details"] = redact(details)
    audit_logger.info(json.dumps(record, sort_keys=True))
    return record
