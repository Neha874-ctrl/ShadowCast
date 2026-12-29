"""Unit and integration tests for the ShadowCast Diferencia comparison engine."""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

DIFERENCIA_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DIFERENCIA_DIR))

from app import (  # noqa: E402
    CLASS_BODY_MISMATCH,
    CLASS_EXTRA_FIELD,
    CLASS_HEADER_MISMATCH,
    CLASS_IDENTICAL,
    CLASS_LATENCY_REGRESSION,
    CLASS_MISSING_FIELD,
    CLASS_REQUEST_FAILURE,
    CLASS_STATUS_MISMATCH,
    EngineConfig,
    compare_responses,
    create_app,
    filter_request_headers,
)


class _RecordingHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def _handle(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length > 0 else b""
        captured = {
            "method": self.command,
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": raw_body.decode("utf-8", errors="replace"),
        }
        self.server.requests.append(captured)

        cfg = self.server.response_cfg
        delay = cfg.get("delay_ms", 0)
        if delay > 0:
            time.sleep(delay / 1000.0)

        status = cfg.get("status", 200)
        resp_body = cfg.get("body", captured)
        content_type = cfg.get("content_type", "application/json")
        extra_headers = cfg.get("headers", {})

        payload = resp_body if isinstance(resp_body, bytes) else json.dumps(resp_body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for k, v in extra_headers.items():
            self.send_header(k, v)
        if self.command != "HEAD":
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_header("Content-Length", "0")
            self.end_headers()

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle
    do_HEAD = _handle
    do_OPTIONS = _handle


@pytest.fixture()
def upstream_servers():
    servers = []
    for _ in range(2):
        srv = HTTPServer(("127.0.0.1", 0), _RecordingHandler)
        srv.requests = []
        srv.response_cfg = {"status": 200, "body": {"ok": True, "price": 100, "timestamp": "t1"}}
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        servers.append(srv)

    yield servers[0], servers[1]

    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _make_client(primary_srv, candidate_srv, **overrides):
    cfg = EngineConfig(
        primary_url=f"http://127.0.0.1:{primary_srv.server_port}",
        candidate_url=f"http://127.0.0.1:{candidate_srv.server_port}",
        timeout_seconds=1.5,
        ignored_fields={"timestamp", "traceId", "requestId"},
        latency_regression_threshold_ms=80.0,
        **overrides,
    )
    app = create_app(cfg)
    return app.test_client()


def test_header_allowlist_strips_sensitive_and_hop_by_hop():
    incoming = {
        "Authorization": "Bearer super-secret",
        "Cookie": "session=abc",
        "X-API-Key": "secret-key",
        "Host": "evil.internal",
        "Connection": "keep-alive",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    out = filter_request_headers(
        incoming,
        {"content-type", "accept", "authorization", "cookie"},
        correlation_id="cid-1",
        shadow=True,
    )
    assert "Authorization" not in out
    assert "Cookie" not in out
    assert "X-API-Key" not in out
    assert "Host" not in out
    assert "Connection" not in out
    assert out["Content-Type"] == "application/json"
    assert out["X-Correlation-ID"] == "cid-1"
    assert out["X-Shadow-Mode"] == "true"


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_forwards_all_http_methods_body_query_and_strips_auth(upstream_servers, method):
    pri, cand = upstream_servers
    client = _make_client(pri, cand)
    body = '{"item":"widget","qty":2}' if method in ("POST", "PUT", "PATCH", "DELETE") else ""
    resp = client.open(
        "/api/orders?dryRun=1&limit=5",
        method=method,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer secret",
            "Cookie": "sid=xyz",
            "X-Shadow-Session-ID": "sc-test-1",
            "X-Correlation-ID": "corr-123",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["X-Correlation-ID"] == "corr-123"
    assert len(pri.requests) == 1
    assert len(cand.requests) == 1

    for recorded, is_shadow in ((pri.requests[0], False), (cand.requests[0], True)):
        assert recorded["method"] == method
        assert recorded["path"] == "/api/orders?dryRun=1&limit=5"
        assert "authorization" not in recorded["headers"]
        assert "cookie" not in recorded["headers"]
        assert recorded["headers"]["x-correlation-id"] == "corr-123"
        if method not in ("GET", "HEAD"):
            assert recorded["body"] == body
        if is_shadow:
            assert recorded["headers"]["x-shadow-mode"] == "true"


def test_ignored_fields_yield_identical_when_only_dynamic_fields_differ():
    result = compare_responses(
        primary_status=200,
        candidate_status=200,
        primary_body=json.dumps({"ok": True, "timestamp": "100", "nested": {"traceId": "a", "val": 1}}).encode(),
        candidate_body=json.dumps({"ok": True, "timestamp": "999", "nested": {"traceId": "b", "val": 1}}).encode(),
        primary_headers={"Content-Type": "application/json; charset=utf-8"},
        candidate_headers={"Content-Type": "application/json"},
        primary_latency_ms=10.0,
        candidate_latency_ms=15.0,
        ignored_fields={"timestamp", "traceId"},
        compared_headers={"content-type"},
        latency_threshold_ms=250.0,
    )
    assert result["classification"] == CLASS_IDENTICAL
    assert result["is_match"] is True


def test_detects_all_diff_classifications():
    # Status mismatch
    r_status = compare_responses(
        primary_status=200, candidate_status=503,
        primary_body=b"{}", candidate_body=b"{}",
        primary_headers={}, candidate_headers={},
        primary_latency_ms=5, candidate_latency_ms=5,
        ignored_fields=set(), compared_headers=set(), latency_threshold_ms=250,
    )
    assert CLASS_STATUS_MISMATCH in r_status["classifications"]
    assert not r_status["is_match"]

    # Missing, extra, value mismatch, header mismatch, latency regression all at once
    r_multi = compare_responses(
        primary_status=200, candidate_status=200,
        primary_body=json.dumps({"keep": 1, "old": "x"}).encode(),
        candidate_body=json.dumps({"keep": 2, "new": "y"}).encode(),
        primary_headers={"Content-Type": "application/json"},
        candidate_headers={"Content-Type": "text/plain"},
        primary_latency_ms=10, candidate_latency_ms=400,
        ignored_fields=set(), compared_headers={"content-type"}, latency_threshold_ms=100,
    )
    assert CLASS_MISSING_FIELD in r_multi["classifications"]
    assert CLASS_EXTRA_FIELD in r_multi["classifications"]
    assert CLASS_BODY_MISMATCH in r_multi["classifications"]
    assert CLASS_HEADER_MISMATCH in r_multi["classifications"]
    assert CLASS_LATENCY_REGRESSION in r_multi["classifications"]
    assert r_multi["missing_fields"] == ["old"]
    assert r_multi["extra_fields"] == ["new"]
    assert not r_multi["is_match"]


def test_write_method_exclusion_skips_shadow_safely(upstream_servers):
    pri, cand = upstream_servers
    client = _make_client(pri, cand, excluded_shadow_methods={"POST", "DELETE"})

    resp = client.post("/payments", data='{"amount":50}', headers={"Content-Type": "application/json"})
    assert resp.status_code == 200
    assert resp.headers["X-ShadowCast-Classification"] == "SKIPPED"
    assert len(pri.requests) == 1
    assert len(cand.requests) == 0

    comps = client.get("/comparisons").get_json()["comparisons"]
    assert comps[-1]["classification"] == "SKIPPED"
    assert "safety policy" in comps[-1]["skipped_reason"]


def test_compare_endpoint_and_request_failure_handling(upstream_servers):
    pri, cand = upstream_servers
    pri.response_cfg = {"status": 200, "body": {"id": 1, "total": 99}}
    cand.response_cfg = {"status": 200, "body": {"id": 1, "total": 42, "extra": True}}
    client = _make_client(pri, cand)

    resp = client.post("/compare", json={
        "method": "POST",
        "path": "/orders",
        "body": {"item": "book"},
        "session_id": "sc-demo-1",
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["session_id"] == "sc-demo-1"
    assert CLASS_EXTRA_FIELD in data["classifications"]
    assert CLASS_BODY_MISMATCH in data["classifications"]

    # Simulate candidate unreachable
    bad_cfg = EngineConfig(
        primary_url=f"http://127.0.0.1:{pri.server_port}",
        candidate_url="http://127.0.0.1:1",
        timeout_seconds=0.3,
    )
    bad_client = create_app(bad_cfg).test_client()
    r_fail = bad_client.get("/orders")
    # Primary MUST still succeed!
    assert r_fail.status_code == 200
    assert r_fail.headers["X-ShadowCast-Classification"] == CLASS_REQUEST_FAILURE
