"""ShadowCast Diferencia differential HTTP response comparison engine.

Forwards requests safely to both Primary and Candidate (shadow) upstreams using
the original HTTP method, query parameters, body, and an explicit allowlist of
non-sensitive headers. Performs deep JSON and metadata comparison honoring
ignoredFields and emits structured classifications plus Prometheus metrics.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import requests
from flask import Flask, Response, jsonify, request
from prometheus_client import Counter, Histogram, start_http_server

# --- Difference Classifications ---
CLASS_IDENTICAL = "IDENTICAL"
CLASS_STATUS_MISMATCH = "STATUS_MISMATCH"
CLASS_BODY_MISMATCH = "BODY_MISMATCH"
CLASS_MISSING_FIELD = "MISSING_FIELD"
CLASS_EXTRA_FIELD = "EXTRA_FIELD"
CLASS_HEADER_MISMATCH = "HEADER_MISMATCH"
CLASS_LATENCY_REGRESSION = "LATENCY_REGRESSION"
CLASS_REQUEST_FAILURE = "REQUEST_FAILURE"

SUPPORTED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

# Explicit safe request-header allowlist. Credentials, cookies, and hop-by-hop
# headers are NEVER forwarded to shadow or echoed blindly.
DEFAULT_ALLOWED_REQUEST_HEADERS = frozenset({
    "accept",
    "accept-language",
    "content-type",
    "content-encoding",
    "user-agent",
    "x-request-id",
    "x-correlation-id",
    "x-shadow-permitted",
    "x-shadow-mode",
})

# Defense-in-depth denylist (enforced even if an operator extends the allowlist).
SENSITIVE_OR_HOP_BY_HOP_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "host",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
})

DEFAULT_COMPARED_RESPONSE_HEADERS = frozenset({
    "content-type",
    "cache-control",
    "content-encoding",
})

# --- Prometheus Metrics (preserving existing metric names) ---
REQ_TOTAL = Counter("diferencia_requests_total", "Total requests handled")
MISMATCH_TOTAL = Counter("diferencia_mismatches_total", "Total response mismatches")
CLASSIFICATION_TOTAL = Counter(
    "diferencia_classifications_total",
    "Total comparison outcomes grouped by classification",
    ["classification"],
)
SKIPPED_TOTAL = Counter(
    "diferencia_skipped_total",
    "Total shadow comparisons skipped due to write-method safety exclusions",
    ["method"],
)
UPSTREAM_LATENCY_MS = Histogram(
    "diferencia_upstream_latency_ms",
    "Observed upstream latency in milliseconds",
    ["upstream"],
    buckets=(5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000),
)
CANDIDATE_RESPONSES = Counter(
    "diferencia_candidate_responses_total",
    "Total candidate upstream responses grouped by session ID and status class",
    ["session_id", "status_class"],
)


@dataclass
class EngineConfig:
    primary_url: str
    candidate_url: str
    timeout_seconds: float = 2.0
    ignored_fields: set[str] = field(default_factory=lambda: {"timestamp", "traceId", "requestId"})
    allowed_request_headers: set[str] = field(default_factory=lambda: set(DEFAULT_ALLOWED_REQUEST_HEADERS))
    compared_response_headers: set[str] = field(default_factory=lambda: set(DEFAULT_COMPARED_RESPONSE_HEADERS))
    excluded_shadow_methods: set[str] = field(default_factory=set)
    latency_regression_threshold_ms: float = 250.0
    max_history: int = 200
    verify_tls: bool = True

    @classmethod
    def from_env(cls) -> "EngineConfig":
        ignored = _parse_csv(os.getenv("IGNORED_FIELDS", "timestamp,traceId,requestId"))
        extra_allowed = {h.lower() for h in _parse_csv(os.getenv("ALLOWED_FORWARD_HEADERS", ""))}
        excluded_methods = {m.upper() for m in _parse_csv(os.getenv("EXCLUDED_SHADOW_METHODS", ""))}
        compared_resp = {h.lower() for h in _parse_csv(os.getenv("COMPARED_RESPONSE_HEADERS", ""))}
        return cls(
            primary_url=os.getenv("PRIMARY_URL", "http://order-service.default.svc.cluster.local:8080").rstrip("/"),
            candidate_url=os.getenv("CANDIDATE_URL", "http://shadow-service.default.svc.cluster.local:8080").rstrip("/"),
            timeout_seconds=float(os.getenv("UPSTREAM_TIMEOUT_SECONDS", "2.0")),
            ignored_fields=ignored,
            allowed_request_headers=set(DEFAULT_ALLOWED_REQUEST_HEADERS) | extra_allowed,
            compared_response_headers=compared_resp or set(DEFAULT_COMPARED_RESPONSE_HEADERS),
            excluded_shadow_methods=excluded_methods,
            latency_regression_threshold_ms=float(os.getenv("LATENCY_REGRESSION_THRESHOLD_MS", "250")),
            max_history=int(os.getenv("COMPARISON_HISTORY_SIZE", "200")),
            verify_tls=os.getenv("UPSTREAM_VERIFY_TLS", "true").lower() != "false",
        )


def _parse_csv(raw: str) -> set[str]:
    return {item.strip() for item in raw.split(",") if item.strip()}


def filter_request_headers(
    incoming_headers: dict[str, str] | list[tuple[str, str]],
    allowed_headers: set[str],
    correlation_id: str,
    shadow: bool = False,
) -> dict[str, str]:
    """Filter incoming headers through an explicit allowlist and hard security denylist."""
    items = incoming_headers.items() if isinstance(incoming_headers, dict) else incoming_headers
    filtered: dict[str, str] = {}
    for key, value in items:
        lk = key.lower()
        if lk in SENSITIVE_OR_HOP_BY_HOP_HEADERS:
            continue
        if lk in allowed_headers:
            filtered[key] = value
    filtered["X-Correlation-ID"] = correlation_id
    if shadow:
        filtered["X-Shadow-Mode"] = "true"
    return filtered


def filter_response_headers(resp_headers: dict[str, str] | Any) -> list[tuple[str, str]]:
    """Strip hop-by-hop and sensitive headers when returning primary response."""
    out: list[tuple[str, str]] = []
    for k, v in resp_headers.items():
        if k.lower() in SENSITIVE_OR_HOP_BY_HOP_HEADERS:
            continue
        out.append((k, v))
    return out


def _join_path(prefix: str, key: str) -> str:
    return f"{prefix}.{key}" if prefix else key


def _compare_json(
    primary: Any,
    candidate: Any,
    ignored_fields: set[str],
    path: str = "",
) -> tuple[list[str], list[str], list[str]]:
    """Recursively compare JSON values.

    Returns (missing_fields, extra_fields, value_mismatches).
    """
    missing: list[str] = []
    extra: list[str] = []
    mismatches: list[str] = []

    if isinstance(primary, dict) and isinstance(candidate, dict):
        p_keys = set(primary.keys()) - ignored_fields
        c_keys = set(candidate.keys()) - ignored_fields

        for key in sorted(p_keys - c_keys):
            full = _join_path(path, key)
            if full not in ignored_fields:
                missing.append(full)
        for key in sorted(c_keys - p_keys):
            full = _join_path(path, key)
            if full not in ignored_fields:
                extra.append(full)
        for key in sorted(p_keys & c_keys):
            full = _join_path(path, key)
            if full in ignored_fields:
                continue
            m, e, v = _compare_json(primary[key], candidate[key], ignored_fields, full)
            missing.extend(m)
            extra.extend(e)
            mismatches.extend(v)
        return missing, extra, mismatches

    if isinstance(primary, list) and isinstance(candidate, list):
        min_len = min(len(primary), len(candidate))
        for idx in range(min_len):
            elem_path = f"{path}[{idx}]"
            m, e, v = _compare_json(primary[idx], candidate[idx], ignored_fields, elem_path)
            missing.extend(m)
            extra.extend(e)
            mismatches.extend(v)
        if len(primary) > len(candidate):
            for idx in range(min_len, len(primary)):
                missing.append(f"{path}[{idx}]")
        elif len(candidate) > len(primary):
            for idx in range(min_len, len(candidate)):
                extra.append(f"{path}[{idx}]")
        return missing, extra, mismatches

    if type(primary) is not type(candidate) or primary != candidate:
        mismatches.append(f"{path or '$'}: primary={primary!r} candidate={candidate!r}")
    return missing, extra, mismatches


def compare_responses(
    *,
    primary_status: int,
    candidate_status: int,
    primary_body: bytes,
    candidate_body: bytes,
    primary_headers: dict[str, str],
    candidate_headers: dict[str, str],
    primary_latency_ms: float,
    candidate_latency_ms: float,
    ignored_fields: set[str],
    compared_headers: set[str],
    latency_threshold_ms: float,
    method: str = "GET",
) -> dict[str, Any]:
    """Compare primary vs candidate HTTP responses and return structured classification details."""
    classifications: list[str] = []
    missing_fields: list[str] = []
    extra_fields: list[str] = []
    body_mismatches: list[str] = []
    header_mismatches: list[dict[str, str]] = []

    if primary_status != candidate_status:
        classifications.append(CLASS_STATUS_MISMATCH)

    # Compare relevant response headers (case-insensitive)
    p_hdr_lower = {k.lower(): v for k, v in primary_headers.items()}
    c_hdr_lower = {k.lower(): v for k, v in candidate_headers.items()}
    for hdr in sorted(compared_headers):
        pv = p_hdr_lower.get(hdr, "")
        cv = c_hdr_lower.get(hdr, "")
        if hdr == "content-type":
            pv = pv.split(";", 1)[0].strip().lower()
            cv = cv.split(";", 1)[0].strip().lower()
        if pv != cv:
            header_mismatches.append({"header": hdr, "primary": pv, "candidate": cv})
    if header_mismatches:
        classifications.append(CLASS_HEADER_MISMATCH)

    # Compare bodies (skip body comparison for HEAD requests)
    if method.upper() != "HEAD":
        p_json, p_is_json = _try_parse_json(primary_body, p_hdr_lower.get("content-type", ""))
        c_json, c_is_json = _try_parse_json(candidate_body, c_hdr_lower.get("content-type", ""))
        if p_is_json and c_is_json:
            missing_fields, extra_fields, body_mismatches = _compare_json(p_json, c_json, ignored_fields)
            if missing_fields:
                classifications.append(CLASS_MISSING_FIELD)
            if extra_fields:
                classifications.append(CLASS_EXTRA_FIELD)
            if body_mismatches:
                classifications.append(CLASS_BODY_MISMATCH)
        else:
            p_text = primary_body.decode("utf-8", errors="replace").strip()
            c_text = candidate_body.decode("utf-8", errors="replace").strip()
            if p_text != c_text:
                body_mismatches.append("raw body text differs")
                classifications.append(CLASS_BODY_MISMATCH)

    latency_delta_ms = round(candidate_latency_ms - primary_latency_ms, 2)
    if latency_delta_ms > latency_threshold_ms:
        classifications.append(CLASS_LATENCY_REGRESSION)

    if not classifications:
        classifications.append(CLASS_IDENTICAL)

    primary_classification = classifications[0]
    return {
        "classification": primary_classification,
        "classifications": classifications,
        "is_match": primary_classification == CLASS_IDENTICAL,
        "primary_status": primary_status,
        "candidate_status": candidate_status,
        "primary_latency_ms": round(primary_latency_ms, 2),
        "candidate_latency_ms": round(candidate_latency_ms, 2),
        "latency_delta_ms": latency_delta_ms,
        "missing_fields": missing_fields,
        "extra_fields": extra_fields,
        "body_mismatches": body_mismatches,
        "header_mismatches": header_mismatches,
        "ignored_fields": sorted(ignored_fields),
    }


def _try_parse_json(body: bytes, content_type: str) -> tuple[Any, bool]:
    if not body:
        return None, False
    is_json_ct = "json" in content_type.lower()
    stripped = body.lstrip()
    if not is_json_ct and not (stripped.startswith(b"{") or stripped.startswith(b"[")):
        return None, False
    try:
        import json

        return json.loads(body.decode("utf-8")), True
    except Exception:
        return None, False


def create_app(config: EngineConfig | None = None, http_session: requests.Session | None = None) -> Flask:
    cfg = config or EngineConfig.from_env()
    app = Flask(__name__)
    session = http_session or requests.Session()
    history: deque[dict[str, Any]] = deque(maxlen=cfg.max_history)
    history_lock = threading.Lock()

    def _record(entry: dict[str, Any]) -> None:
        with history_lock:
            history.append(entry)

    def _build_url(base_url: str, path: str, query_string: bytes) -> str:
        target = f"{base_url}/{path.lstrip('/')}" if path else f"{base_url}/"
        if query_string:
            target = f"{target}?{query_string.decode('utf-8', errors='replace')}"
        return target

    def _execute_comparison(
        *,
        method: str,
        path: str,
        query_string: bytes,
        incoming_headers: list[tuple[str, str]] | dict[str, str],
        body: bytes,
        session_id: str,
        correlation_id: str,
        extra_ignored: set[str] | None = None,
    ) -> tuple[requests.Response | None, dict[str, Any]]:
        ignored = set(cfg.ignored_fields)
        if extra_ignored:
            ignored |= extra_ignored

        p_url = _build_url(cfg.primary_url, path, query_string)
        c_url = _build_url(cfg.candidate_url, path, query_string)
        p_headers = filter_request_headers(incoming_headers, cfg.allowed_request_headers, correlation_id, shadow=False)
        c_headers = filter_request_headers(incoming_headers, cfg.allowed_request_headers, correlation_id, shadow=True)

        p_start = time.perf_counter()
        try:
            p_res = session.request(
                method=method,
                url=p_url,
                headers=p_headers,
                data=body if method not in ("GET", "HEAD") else None,
                timeout=cfg.timeout_seconds,
                allow_redirects=False,
                verify=cfg.verify_tls,
            )
            p_latency_ms = (time.perf_counter() - p_start) * 1000
            UPSTREAM_LATENCY_MS.labels(upstream="primary").observe(p_latency_ms)
        except requests.RequestException as exc:
            p_latency_ms = (time.perf_counter() - p_start) * 1000
            MISMATCH_TOTAL.inc()
            CLASSIFICATION_TOTAL.labels(classification=CLASS_REQUEST_FAILURE).inc()
            record = {
                "correlation_id": correlation_id,
                "session_id": session_id,
                "method": method,
                "path": f"/{path.lstrip('/')}",
                "timestamp": time.time(),
                "classification": CLASS_REQUEST_FAILURE,
                "classifications": [CLASS_REQUEST_FAILURE],
                "is_match": False,
                "primary_latency_ms": round(p_latency_ms, 2),
                "candidate_latency_ms": 0.0,
                "error": f"primary upstream failed: {exc}",
            }
            _record(record)
            return None, record

        # Enforce write/side-effect safety exclusion policy
        if method in cfg.excluded_shadow_methods:
            SKIPPED_TOTAL.labels(method=method).inc()
            record = {
                "correlation_id": correlation_id,
                "session_id": session_id,
                "method": method,
                "path": f"/{path.lstrip('/')}",
                "timestamp": time.time(),
                "classification": "SKIPPED",
                "classifications": ["SKIPPED"],
                "is_match": True,
                "skipped_reason": f"method {method} excluded by EXCLUDED_SHADOW_METHODS safety policy",
                "primary_status": p_res.status_code,
                "primary_latency_ms": round(p_latency_ms, 2),
                "candidate_latency_ms": 0.0,
            }
            _record(record)
            return p_res, record

        c_start = time.perf_counter()
        try:
            c_res = session.request(
                method=method,
                url=c_url,
                headers=c_headers,
                data=body if method not in ("GET", "HEAD") else None,
                timeout=cfg.timeout_seconds,
                allow_redirects=False,
                verify=cfg.verify_tls,
            )
            c_latency_ms = (time.perf_counter() - c_start) * 1000
            UPSTREAM_LATENCY_MS.labels(upstream="candidate").observe(c_latency_ms)
            CANDIDATE_RESPONSES.labels(
                session_id=session_id or "default",
                status_class=f"{c_res.status_code // 100}xx",
            ).inc()
        except requests.RequestException as exc:
            c_latency_ms = (time.perf_counter() - c_start) * 1000
            CANDIDATE_RESPONSES.labels(session_id=session_id or "default", status_class="error").inc()
            MISMATCH_TOTAL.inc()
            CLASSIFICATION_TOTAL.labels(classification=CLASS_REQUEST_FAILURE).inc()
            record = {
                "correlation_id": correlation_id,
                "session_id": session_id,
                "method": method,
                "path": f"/{path.lstrip('/')}",
                "timestamp": time.time(),
                "classification": CLASS_REQUEST_FAILURE,
                "classifications": [CLASS_REQUEST_FAILURE],
                "is_match": False,
                "primary_status": p_res.status_code,
                "candidate_status": 0,
                "primary_latency_ms": round(p_latency_ms, 2),
                "candidate_latency_ms": round(c_latency_ms, 2),
                "error": f"candidate upstream failed: {exc}",
            }
            _record(record)
            return p_res, record

        diff = compare_responses(
            primary_status=p_res.status_code,
            candidate_status=c_res.status_code,
            primary_body=p_res.content,
            candidate_body=c_res.content,
            primary_headers=dict(p_res.headers),
            candidate_headers=dict(c_res.headers),
            primary_latency_ms=p_latency_ms,
            candidate_latency_ms=c_latency_ms,
            ignored_fields=ignored,
            compared_headers=cfg.compared_response_headers,
            latency_threshold_ms=cfg.latency_regression_threshold_ms,
            method=method,
        )
        if not diff["is_match"]:
            MISMATCH_TOTAL.inc()
        for cls_name in diff["classifications"]:
            CLASSIFICATION_TOTAL.labels(classification=cls_name).inc()

        record = {
            "correlation_id": correlation_id,
            "session_id": session_id,
            "method": method,
            "path": f"/{path.lstrip('/')}",
            "timestamp": time.time(),
            **diff,
        }
        _record(record)
        return p_res, record

    @app.route("/healthz", methods=["GET"])
    def healthz() -> Response:
        return jsonify({
            "status": "ok",
            "primary_url": cfg.primary_url,
            "candidate_url": cfg.candidate_url,
            "excluded_shadow_methods": sorted(cfg.excluded_shadow_methods),
        })

    @app.route("/comparisons", methods=["GET"])
    def list_comparisons() -> Response:
        session_filter = request.args.get("session_id")
        cls_filter = request.args.get("classification")
        limit = min(max(int(request.args.get("limit", "50")), 1), cfg.max_history)
        with history_lock:
            items = list(history)
        if session_filter:
            items = [i for i in items if i.get("session_id") == session_filter]
        if cls_filter:
            items = [i for i in items if cls_filter in i.get("classifications", [])]
        return jsonify({"comparisons": items[-limit:], "total": len(items)})

    @app.route("/compare", methods=["POST"])
    def compare_endpoint() -> tuple[Response, int]:
        payload = request.get_json(silent=True) or {}
        method = str(payload.get("method", "GET")).upper()
        if method not in SUPPORTED_METHODS:
            return jsonify({"error": f"unsupported method: {method}"}), 400
        path = str(payload.get("path", "")).lstrip("/")
        query_raw = str(payload.get("query", "")).encode("utf-8")
        body_raw = payload.get("body", "")
        body_bytes = body_raw.encode("utf-8") if isinstance(body_raw, str) else _encode_json_body(body_raw)
        incoming_headers = payload.get("headers") or {}
        extra_ignored = set(payload.get("ignored_fields") or [])
        session_id = str(payload.get("session_id") or request.headers.get("X-Shadow-Session-ID", "default"))
        correlation_id = str(payload.get("correlation_id") or request.headers.get("X-Correlation-ID") or uuid.uuid4())

        REQ_TOTAL.inc()
        p_res, record = _execute_comparison(
            method=method,
            path=path,
            query_string=query_raw,
            incoming_headers=incoming_headers,
            body=body_bytes,
            session_id=session_id,
            correlation_id=correlation_id,
            extra_ignored=extra_ignored,
        )
        status_code = 200 if p_res is not None else 502
        return jsonify(record), status_code

    @app.route("/", defaults={"path": ""}, methods=SUPPORTED_METHODS)
    @app.route("/<path:path>", methods=SUPPORTED_METHODS)
    def proxy(path: str) -> Response:
        REQ_TOTAL.inc()
        correlation_id = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())
        session_id = request.headers.get("X-Shadow-Session-ID", "default")
        hdr_ignored = _parse_csv(request.headers.get("X-Shadow-Ignored-Fields", ""))

        p_res, record = _execute_comparison(
            method=request.method.upper(),
            path=path,
            query_string=request.query_string,
            incoming_headers=list(request.headers.items()),
            body=request.get_data(),
            session_id=session_id,
            correlation_id=correlation_id,
            extra_ignored=hdr_ignored,
        )
        if p_res is None:
            return jsonify(record), 502

        resp_headers = filter_response_headers(p_res.headers)
        resp_headers.append(("X-Correlation-ID", correlation_id))
        resp_headers.append(("X-ShadowCast-Classification", record["classification"]))
        return Response(p_res.content, status=p_res.status_code, headers=resp_headers)

    return app


def _encode_json_body(value: Any) -> bytes:
    import json

    return json.dumps(value).encode("utf-8")


if __name__ == "__main__":
    metrics_port = int(os.getenv("METRICS_PORT", "8060"))
    proxy_port = int(os.getenv("PROXY_PORT", "8080"))
    start_http_server(metrics_port)
    create_app().run(host="0.0.0.0", port=proxy_port)
