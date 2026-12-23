"""Formatting, validation-display, and safe browser launch helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse


def is_safe_http_url(url: str) -> bool:
    """Allow opening only http/https URLs with a non-empty host in a browser."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def format_timestamp(iso_str: Optional[str]) -> str:
    """Format an ISO-8601 timestamp into a concise local display string."""
    if not iso_str:
        return "—"
    try:
        cleaned = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        return local_dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso_str


def format_time_short(dt: Optional[datetime] = None) -> str:
    """Format current local clock time as HH:MM:SS."""
    target = dt.astimezone() if dt is not None else datetime.now().astimezone()
    return target.strftime("%H:%M:%S")


def format_float(value: Any, decimals: int = 2, suffix: str = "") -> str:
    """Safely format a numeric value with optional unit suffix."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if num != num:  # NaN
        return "—"
    return f"{num:.{decimals}f}{suffix}"


def format_signed_delta(value: Any, decimals: int = 2, suffix: str = "") -> str:
    """Format a signed difference value such as '+2.50 ms' or '-0.12%'."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if num != num:
        return "—"
    sign = "+" if num > 0 else ""
    return f"{sign}{num:.{decimals}f}{suffix}"


def short_host(url: str) -> str:
    """Return host[:port] from a URL for compact UI display."""
    if not url:
        return "—"
    try:
        parsed = urlparse(url)
        return parsed.netloc or url
    except ValueError:
        return url


def redact_secrets(text: str, secret: str) -> str:
    """Remove any accidental occurrence of an API token from error text."""
    if not text:
        return ""
    if secret and len(secret) >= 4 and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def extract_error_detail(payload: Any, fallback: str = "Request failed") -> str:
    """Extract a readable message from FastAPI HTTPException or Pydantic 422 payloads."""
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        if isinstance(detail, list) and detail:
            parts: list[str] = []
            for item in detail:
                if isinstance(item, dict):
                    loc = ".".join(str(p) for p in item.get("loc", []) if p != "body")
                    msg = str(item.get("msg", "")).strip()
                    if loc and msg:
                        parts.append(f"{loc}: {msg}")
                    elif msg:
                        parts.append(msg)
                else:
                    parts.append(str(item))
            if parts:
                return "; ".join(parts)
        err = payload.get("error")
        if isinstance(err, str) and err.strip():
            return err.strip()
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    return fallback
