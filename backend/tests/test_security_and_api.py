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


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://[::1]:8080/",
        "http://0.0.0.0:8080/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://[::ffff:127.0.0.1]:8080/",
        "http://2130706433:8080/",
    ],
)
def test_ssrf_blocks_ipv6_unspecified_and_obfuscated_literals(bad_url):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        security.validate_url_ssrf(bad_url)
    assert exc_info.value.status_code == 422


def test_ssrf_pinned_http_get_prevents_dns_rebinding_and_blocks_redirects():
    import asyncio
    from fastapi import HTTPException
    import httpx

    captured: list[tuple[str, dict, dict]] = []

    class FakeAsyncClient:
        def __init__(self, **_kwargs):
            self.follow_redirects = _kwargs.get("follow_redirects")
            assert self.follow_redirects is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None, extensions=None):
            captured.append((url, dict(headers or {}), dict(extensions or {})))
            if "/redirect" in url:
                return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
            return httpx.Response(200, text="ok")

    with patch("app.security.httpx.AsyncClient", FakeAsyncClient):
        # Even if DNS later rebinds evil.example.com -> 127.0.0.1, pinned_http_get dials 93.184.216.34 directly
        resp = asyncio.run(security.pinned_http_get("https://evil.example.com/healthz", "93.184.216.34"))
        assert resp.status_code == 200
        assert captured[0][0] == "https://93.184.216.34:443/healthz"
        assert captured[0][1]["Host"] == "evil.example.com"
        assert captured[0][2]["sni_hostname"] == "evil.example.com"

        # 302 redirect to metadata endpoint must be rejected with 422
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(security.pinned_http_get("http://evil.example.com/redirect", "93.184.216.34"))
        assert exc_info.value.status_code == 422
        assert "Redirect (302)" in exc_info.value.detail

        # Passing a restricted IP directly to pinned_http_get must fail closed
        with pytest.raises(HTTPException) as exc_info2:
            asyncio.run(security.pinned_http_get("http://evil.example.com/", "169.254.169.254"))
        assert exc_info2.value.status_code == 422


def test_token_expiration_revocation_rotation_and_restart_persistence(tmp_path: Path):
    import concurrent.futures
    import time

    rev_file = tmp_path / "revocations.json"
    mgr = security.TokenManager(state_file=rev_file)

    tok_valid = security.generate_secure_token()
    tok_expired = security.generate_secure_token()
    assert len(tok_valid) >= 32 and tok_valid != tok_expired

    mgr.register_token(tok_valid, expires_at=time.time() + 300)
    mgr.register_token(tok_expired, expires_at=time.time() - 5)

    assert mgr.verify(tok_valid) == (True, "ok")
    assert mgr.verify(tok_expired) == (False, "expired_api_token")

    # Rotate with revoke_old=True -> old token stops working immediately
    tok_rotated = mgr.rotate_token(revoke_old=True)
    assert mgr.verify(tok_rotated) == (True, "ok")
    assert mgr.verify(tok_valid) == (False, "revoked_api_token")

    # Revocations persisted as SHA-256 digests only (never plaintext)
    persisted_text = rev_file.read_text(encoding="utf-8")
    assert tok_valid not in persisted_text
    assert tok_rotated not in persisted_text

    # Simulated restart: fresh TokenManager loads revocation digests from disk
    restarted = security.TokenManager(state_file=rev_file)
    restarted.register_token(tok_rotated)
    restarted._load_revocations_locked()
    assert restarted.verify(tok_valid) == (False, "revoked_api_token")
    assert restarted.verify(tok_rotated) == (True, "ok")

    # Concurrent rotations must always leave exactly one active valid token (never empty/corrupt)
    def do_rotate(_: int) -> str:
        return mgr.rotate_token(revoke_old=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        rotated_tokens = list(pool.map(do_rotate, range(16)))

    active = mgr.active_tokens()
    assert len(active) == 1
    assert active[0] in rotated_tokens
    assert mgr.verify(active[0]) == (True, "ok")


def test_helm_rbac_and_workload_security_least_privilege():
    import subprocess
    import yaml

    repo_root = Path(__file__).resolve().parent.parent.parent
    rendered = subprocess.check_output(
        ["helm", "template", "shadowcast", str(repo_root / "charts" / "shadowcast")],
        text=True,
    )
    docs = [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]

    for doc in docs:
        kind = doc.get("kind")
        name = (doc.get("metadata") or {}).get("name", "")
        if kind == "ClusterRole" and name == "shadowcast-controller-manager-role":
            for rule in doc.get("rules", []):
                assert "configmaps" not in rule.get("resources", []), "operator must not have unused configmaps RBAC"
                assert "*" not in rule.get("verbs", [])
        if kind == "ClusterRole" and name == "prometheus-role":
            for rule in doc.get("rules", []):
                assert "nodes/proxy" not in rule.get("resources", []), "prometheus must not have nodes/proxy access"
        if kind == "ClusterRoleBinding":
            assert doc.get("roleRef", {}).get("name") != "cluster-admin"
        if kind == "Deployment":
            pod_spec = doc["spec"]["template"]["spec"]
            assert not pod_spec.get("hostNetwork", False)
            for vol in pod_spec.get("volumes", []):
                assert "hostPath" not in vol
            for c in pod_spec.get("containers", []):
                sc = c.get("securityContext") or {}
                assert sc.get("privileged") is not True
                assert sc.get("allowPrivilegeEscalation") is False
                assert "ALL" in (sc.get("capabilities") or {}).get("drop", [])
            if name in {"envoy-proxy", "diferencia"}:
                assert pod_spec.get("automountServiceAccountToken") is False
            if name == "diferencia":
                assert pod_spec["securityContext"]["runAsNonRoot"] is True
                assert pod_spec["securityContext"]["runAsUser"] == 10001
                assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
                c = pod_spec["containers"][0]
                assert c["securityContext"]["readOnlyRootFilesystem"] is True
                assert "pip install" not in " ".join(c.get("command", []) + c.get("args", []))


def test_token_manager_fails_closed_when_persistence_required_or_corrupt(tmp_path: Path):
    # Empty state_file with persistence_required=True must fail startup
    no_file = security.TokenManager(state_file=None, persistence_required=True)
    with pytest.raises(RuntimeError, match="TOKEN_STATE_FILE is empty"):
        no_file.refresh()

    # Corrupt JSON revocation file must fail closed (never silently accept revoked tokens)
    bad_file = tmp_path / "corrupt_tokens.json"
    bad_file.write_text("{corrupt-json", encoding="utf-8")
    corrupt_mgr = security.TokenManager(state_file=bad_file, persistence_required=True)
    with pytest.raises(RuntimeError, match="Corrupt or unreadable token revocation state"):
        corrupt_mgr.refresh()

    # Valid persistent store rejects re-registering a previously revoked token
    good_file = tmp_path / "token_state.json"
    mgr = security.TokenManager(state_file=good_file, persistence_required=True)
    tok = security.generate_secure_token()
    mgr.register_token(tok)
    mgr.revoke_token(tok)
    with pytest.raises(ValueError, match="previously revoked"):
        mgr.register_token(tok)

    # Fresh instance loads revocation and rejects the revoked token
    restarted = security.TokenManager(state_file=good_file, persistence_required=True)
    assert restarted.verify(tok) == (False, "revoked_api_token")
