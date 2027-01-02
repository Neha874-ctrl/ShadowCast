"""Unit tests for ShadowCast Cockpit config, formatting, and HTTPX API client."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from shadowcast_gtk.api_client import (
    APIError,
    AuthenticationError,
    BackendConnectionError,
    ConfigError,
    ResponseParseError,
    ShadowCastClient,
)
from shadowcast_gtk.config import ShadowCastConfig, load_config
from shadowcast_gtk.utils.formatting import (
    extract_error_detail,
    format_float,
    format_signed_delta,
    is_safe_http_url,
    redact_secrets,
)


def _make_config(
    *,
    server_url: str = "http://localhost:8000",
    api_token: str = "super-secret-token-9876",
    workspace: str = "default",
) -> ShadowCastConfig:
    return ShadowCastConfig(
        server_url=server_url,
        api_token=api_token,
        default_workspace=workspace,
        exists=True,
    )


def _make_client(handler, *, config: ShadowCastConfig | None = None) -> ShadowCastClient:
    return ShadowCastClient(
        config=config or _make_config(),
        transport=httpx.MockTransport(handler),
    )


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------

def test_load_config_missing_file(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "does-not-exist.toml")
    assert cfg.exists is False
    assert cfg.has_token is False
    assert cfg.error is not None
    assert "shadowcast login" in cfg.error


def test_load_config_malformed_toml(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_text("server_url = [unclosed", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.exists is True
    assert cfg.error is not None
    assert "Malformed TOML" in cfg.error


def test_load_config_valid_and_redacts_token(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_text(
        'server_url = "https://sc.example.com/"\n'
        'api_token = "tok_live_abcdef1234"\n'
        'default_workspace = "payments"\n',
        encoding="utf-8",
    )
    cfg = load_config(p)
    assert cfg.exists is True
    assert cfg.error is None
    assert cfg.normalized_server_url == "https://sc.example.com"
    assert cfg.default_workspace == "payments"
    assert cfg.has_token is True
    assert "tok_live_abcdef1234" not in repr(cfg)
    assert cfg.masked_token.endswith("1234")
    assert "abcdef" not in cfg.masked_token


def test_load_config_missing_token(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_text('server_url = "http://localhost:8000"\napi_token = ""\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg.exists is True
    assert cfg.has_token is False
    assert cfg.error is not None


# ---------------------------------------------------------------------------
# Formatting helper tests
# ---------------------------------------------------------------------------

def test_is_safe_http_url() -> None:
    assert is_safe_http_url("http://localhost:3000/d/shadowcast-live") is True
    assert is_safe_http_url("https://grafana.example.com/d/abc?orgId=1") is True
    assert is_safe_http_url("javascript:alert(1)") is False
    assert is_safe_http_url("file:///etc/passwd") is False
    assert is_safe_http_url("") is False
    assert is_safe_http_url("http://") is False


def test_extract_error_detail_variants() -> None:
    assert extract_error_detail({"detail": "SSRF blocked"}) == "SSRF blocked"
    pydantic_err = {
        "detail": [
            {"loc": ["body", "primary_url"], "msg": "Input should be a valid URL"},
            {"loc": ["body", "mirror_percentage"], "msg": "should be <= 100"},
        ]
    }
    assert (
        extract_error_detail(pydantic_err)
        == "primary_url: Input should be a valid URL; mirror_percentage: should be <= 100"
    )
    assert extract_error_detail("raw text") == "raw text"
    assert extract_error_detail(None, "fallback") == "fallback"


def test_redact_and_numeric_formatting() -> None:
    assert redact_secrets("leaked super-secret-token-9876 here", "super-secret-token-9876") == (
        "leaked [REDACTED] here"
    )
    assert format_float(12.3456, 2, " ms") == "12.35 ms"
    assert format_float(float("nan")) == "—"
    assert format_signed_delta(2.5, 2, " ms") == "+2.50 ms"
    assert format_signed_delta(-1.25, 2, "%") == "-1.25%"


# ---------------------------------------------------------------------------
# API client endpoint & error tests
# ---------------------------------------------------------------------------

def test_healthz_does_not_require_auth() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"status": "ok", "k8s_connected": False, "active_sessions": 0})

    client = _make_client(handler, config=_make_config(api_token=""))
    res = client.healthz()
    assert res["status"] == "ok"
    assert "Authorization" not in seen[0].headers


def test_missing_token_raises_config_error() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Should not send request without token")

    client = _make_client(handler, config=_make_config(api_token=""))
    with pytest.raises(ConfigError):
        client.list_sessions()


def test_auth_error_401_and_403() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "Invalid ShadowCast API token."})

    client = _make_client(handler)
    with pytest.raises(AuthenticationError) as exc_info:
        client.verify_auth()
    assert exc_info.value.status_code == 403


def test_ssrf_preflight_422_and_secret_redaction() -> None:
    secret = "super-secret-token-9876"

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": f"Security Violation (ref {secret})"})

    client = _make_client(handler, config=_make_config(api_token=secret))
    with pytest.raises(APIError) as exc_info:
        client.preflight("http://169.254.169.254/", "http://example.com/")
    assert exc_info.value.status_code == 422
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_session_lifecycle_contracts() -> None:
    calls: list[tuple[str, str, dict | None, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        calls.append((req.method, req.url.path, body, req.headers.get("Authorization")))
        if req.method == "POST" and req.url.path == "/api/v1/sessions":
            return httpx.Response(201, json={"id": "sc-demo-1", "status": "INITIALIZED", "mirror_percentage": 30})
        if req.method == "POST" and req.url.path == "/api/v1/sessions/sc-demo-1/apply":
            return httpx.Response(
                200,
                json={"id": "sc-demo-1", "status": "ACTIVE", "mirror_percentage": 30, "grafana_url": "http://localhost:3000/d/x"},
            )
        if req.method == "PATCH" and req.url.path == "/api/v1/sessions/sc-demo-1/percentage":
            return httpx.Response(200, json={"id": "sc-demo-1", "mirror_percentage": body["mirror_percentage"]})
        if req.method == "POST" and req.url.path == "/api/v1/sessions/sc-demo-1/pause":
            return httpx.Response(200, json={"id": "sc-demo-1", "status": "PAUSED", "mirror_percentage": 30})
        if req.method == "DELETE" and req.url.path == "/api/v1/sessions/sc-demo-1":
            return httpx.Response(200, json={"deleted": True, "session_id": "sc-demo-1"})
        if req.method == "GET" and req.url.path == "/api/v1/sessions/sc-demo-1/metrics":
            assert req.url.params["window"] == "900"
            return httpx.Response(200, json={"session_id": "sc-demo-1", "primary": {}, "shadow": {}, "delta": {}})
        if req.method == "GET" and req.url.path == "/api/v1/sessions/sc-demo-1/timeseries":
            assert req.url.params["minutes"] == "15"
            return httpx.Response(200, json={"session_id": "sc-demo-1", "primary_rps": [], "shadow_rps": []})
        if req.method == "GET" and req.url.path == "/api/v1/anomalies":
            assert req.url.params["session_id"] == "sc-demo-1"
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"detail": "Not found"})

    client = _make_client(handler)
    created = client.create_session(
        name="demo",
        primary_url="https://pri.example.com",
        shadow_url="https://shad.example.com",
        mirror_percentage=30,
        workspace="checkout",
    )
    assert created["status"] == "INITIALIZED"
    applied = client.apply_session("sc-demo-1")
    assert applied["status"] == "ACTIVE"
    updated = client.set_percent("sc-demo-1", 150)  # clamped to 100
    assert updated["mirror_percentage"] == 100
    paused = client.pause_session("sc-demo-1")
    assert paused["status"] == "PAUSED"
    client.get_metrics("sc-demo-1", window_seconds=900)
    client.get_timeseries("sc-demo-1", minutes=15)
    client.list_anomalies(session_id="sc-demo-1")
    deleted = client.delete_session("sc-demo-1")
    assert deleted["deleted"] is True

    assert calls[0][2]["workspace"] == "checkout"
    assert calls[0][2]["inject_shadow_header"] is True
    assert calls[0][2]["strip_auth_headers"] is True
    assert calls[0][2]["circuit_breaker_threshold"] == 0.20
    assert all(auth == "Bearer super-secret-token-9876" for _, _, _, auth in calls)
    client.close()


def test_timeout_and_invalid_json() -> None:
    def timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(BackendConnectionError):
        _make_client(timeout_handler).list_sessions()

    def bad_json_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not json</html>", headers={"content-type": "text/html"})

    with pytest.raises(ResponseParseError):
        _make_client(bad_json_handler).list_sessions()


def test_reset_circuit_breaker() -> None:
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        return httpx.Response(200, json={"id": "sc-1", "status": "ACTIVE", "circuit_breaker": {"state": "CLOSED"}})

    client = _make_client(handler)
    res = client.reset_circuit_breaker("sc-1")
    assert seen == [("POST", "/api/v1/sessions/sc-1/circuit-breaker/reset")]
    assert res["status"] == "ACTIVE"
    client.close()
