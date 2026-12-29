"""Security, auth, SSRF, audit-logging, and API lifecycle tests for ShadowCast FastAPI backend."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

# Use isolated temp data dir so tests never touch user's backend/data/sessions.json
_TMP_DIR = tempfile.mkdtemp(prefix="shadowcast-backend-tests-")
os.environ["SHADOWCAST_DATA_DIR"] = _TMP_DIR
os.environ["SHADOWCAST_ENV"] = "production"
os.environ["SHADOWCAST_DEV_MODE"] = "0"
os.environ["SHADOWCAST_API_TOKEN"] = "a" * 32

from app import audit, config, main, security  # noqa: E402


@pytest.fixture(autouse=True)
def reset_state_and_tokens(monkeypatch):
    main.SESSIONS.clear()
    main.ANOMALIES.clear()
    monkeypatch.setenv("SHADOWCAST_ENV", "production")
    monkeypatch.setenv("SHADOWCAST_DEV_MODE", "0")
    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "primary-token-0123456789abcdef")
    monkeypatch.delenv("SHADOWCAST_API_TOKEN_NEXT", raising=False)
    monkeypatch.delenv("SHADOWCAST_API_TOKENS", raising=False)
    monkeypatch.setattr(config, "SHADOWCAST_ENV", "production")
    monkeypatch.setattr(config, "DEV_MODE", False)
    monkeypatch.setattr(config, "ALLOW_PRIVATE_CIDRS", [])
    monkeypatch.setattr(security, "ALLOW_PRIVATE_CIDRS", [])
    security.refresh_tokens()


def test_production_fails_closed_on_missing_or_weak_or_placeholder_token(monkeypatch):
    monkeypatch.delenv("SHADOWCAST_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="without SHADOWCAST_API_TOKEN"):
        config.validate_security_config()

    monkeypatch.setenv("SHADOWCAST_API_TOKEN", config.INSECURE_PLACEHOLDER_TOKEN)
    with pytest.raises(RuntimeError, match="placeholder token"):
        config.validate_security_config()

    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "too-short")
    with pytest.raises(RuntimeError, match="weak API token"):
        config.validate_security_config()


def test_token_rotation_accepts_current_and_next_token(monkeypatch):
    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "old-token-0123456789abcdef")
    monkeypatch.setenv("SHADOWCAST_API_TOKEN_NEXT", "new-token-fedcba9876543210")
    security.refresh_tokens()

    with TestClient(main.app) as client:
        assert client.get("/api/v1/auth/verify", headers={"Authorization": "Bearer old-token-0123456789abcdef"}).status_code == 200
        assert client.get("/api/v1/auth/verify", headers={"Authorization": "Bearer new-token-fedcba9876543210"}).status_code == 200
        assert client.get("/api/v1/auth/verify", headers={"Authorization": "Bearer wrong-token-00000000000000"}).status_code == 403
        assert client.get("/api/v1/auth/verify").status_code == 401


def test_audit_log_redacts_secrets():
    rec = audit.emit_audit_event(
        "test.event",
        resource="sc-1",
        details={
            "api_token": "super-secret-token",
            "Authorization": "Bearer abc",
            "nested": {"password": "pw", "safe": "ok"},
        },
    )
    encoded = json.dumps(rec)
    assert "super-secret-token" not in encoded
    assert "Bearer abc" not in encoded
    assert "pw" not in encoded
    assert rec["details"]["api_token"] == "[REDACTED]"
    assert rec["details"]["Authorization"] == "[REDACTED]"
    assert rec["details"]["nested"]["password"] == "[REDACTED]"
    assert rec["details"]["nested"]["safe"] == "ok"


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://user:pass@example.com/",
        "http://localhost:8080/",
        "http://127.0.0.1:8080/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/",
        "http://10.0.0.5:8080/",
        "http://192.168.1.10:8080/",
        "http://kubernetes.default.svc.cluster.local/api",
        "http://metadata.google.internal/",
    ],
)
def test_ssrf_blocks_restricted_urls(bad_url):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        security.validate_url_ssrf(bad_url)
    assert exc_info.value.status_code == 422


def test_ssrf_blocks_multi_record_dns_if_any_ip_is_private():
    from fastapi import HTTPException

    fake_records = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80)),
    ]
    with patch("app.security.socket.getaddrinfo", return_value=fake_records):
        with pytest.raises(HTTPException) as exc_info:
            security.validate_url_ssrf("http://rebind.example.com/")
    assert exc_info.value.status_code == 422
    assert "169.254.169.254" in exc_info.value.detail


def test_ssrf_allows_verified_k8s_service(monkeypatch):
    monkeypatch.setattr(
        security.k8s_bridge,
        "list_cluster_services",
        lambda: [{"name": "order-service", "namespace": "default", "ports": [8080]}],
    )
    assert security.validate_url_ssrf("http://order-service.default.svc.cluster.local:8080/") == "k8s-service:order-service"

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        security.validate_url_ssrf("http://unknown-svc.default.svc.cluster.local:8080/")
    assert exc_info.value.status_code == 422


def test_session_lifecycle_and_prometheus_http_sd(monkeypatch):
    monkeypatch.setattr(
        security.k8s_bridge,
        "list_cluster_services",
        lambda: [
            {"name": "order-service", "namespace": "default", "ports": [8080]},
            {"name": "shadow-service", "namespace": "default", "ports": [8080]},
        ],
    )
    monkeypatch.setattr(
        main.k8s_bridge,
        "upsert_shadow_policy",
        lambda s, pct: {"synced": True, "crd_name": s["id"], "mirrorPercentage": pct},
    )
    monkeypatch.setattr(main.k8s_bridge, "delete_shadow_policy", lambda sid: None)

    headers = {"Authorization": "Bearer primary-token-0123456789abcdef"}
    with TestClient(main.app) as client:
        # Unauthenticated mutation must fail
        assert client.post("/api/v1/sessions", json={}).status_code == 401

        create = client.post(
            "/api/v1/sessions",
            headers=headers,
            json={
                "name": "checkout-v2",
                "workspace": "default",
                "primary_url": "http://order-service.default.svc.cluster.local:8080/",
                "shadow_url": "http://shadow-service.default.svc.cluster.local:8080/",
                "mirror_percentage": 25,
            },
        )
        assert create.status_code == 201
        sid = create.json()["id"]

        # Not yet in HTTP SD until applied
        assert client.get("/api/v1/prometheus/targets").json() == []

        applied = client.post(f"/api/v1/sessions/{sid}/apply", headers=headers)
        assert applied.status_code == 200
        assert applied.json()["status"] == "ACTIVE"
        assert "var-primary_host=order-service" in applied.json()["grafana_url"]
        assert "var-shadow_host=diferencia-service" in applied.json()["grafana_url"]

        targets = client.get("/api/v1/prometheus/targets").json()
        assert len(targets) == 2
        assert {t["labels"]["component"] for t in targets} == {"envoy", "diferencia"}

        patched = client.patch(f"/api/v1/sessions/{sid}/percentage", headers=headers, json={"mirror_percentage": 50})
        assert patched.status_code == 200
        assert patched.json()["mirror_percentage"] == 50

        paused = client.post(f"/api/v1/sessions/{sid}/pause", headers=headers)
        assert paused.status_code == 200
        assert paused.json()["status"] == "PAUSED"
        assert client.get("/api/v1/prometheus/targets").json() == []

        deleted = client.delete(f"/api/v1/sessions/{sid}", headers=headers)
        assert deleted.status_code == 200
        assert client.get("/api/v1/sessions", headers=headers).json() == []
