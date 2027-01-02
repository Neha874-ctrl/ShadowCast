"""Comprehensive tests for Problem #1: per-session circuit-breaker isolation."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

_TMP_DIR = tempfile.mkdtemp(prefix="shadowcast-cb-tests-")
os.environ["SHADOWCAST_DATA_DIR"] = _TMP_DIR
os.environ["SHADOWCAST_ENV"] = "production"
os.environ["SHADOWCAST_DEV_MODE"] = "0"
os.environ["SHADOWCAST_API_TOKEN"] = "a" * 32

from app import main, security  # noqa: E402
from app.circuit_breaker import CircuitBreakerRegistry, build_shadow_error_rate_query  # noqa: E402
from app.state_store import SessionStateStore  # noqa: E402


def _sess(sid: str, shadow_svc: str, threshold: float = 0.20, cooldown: float = 30.0, auto_recover: bool = False) -> dict:
    return {
        "id": sid,
        "workspace": "default",
        "name": sid,
        "primary_url": f"http://{sid}-primary.default.svc.cluster.local:8080/",
        "shadow_url": f"http://{shadow_svc}.default.svc.cluster.local:8080/",
        "mirror_percentage": 25,
        "inject_shadow_header": True,
        "strip_auth_headers": True,
        "circuit_breaker_threshold": threshold,
        "circuit_breaker_cooldown_seconds": cooldown,
        "circuit_breaker_auto_recover": auto_recover,
        "circuit_breaker_active": False,
        "status": "ACTIVE",
        "prometheus_active": True,
        "grafana_url": None,
    }


def _reset(monkeypatch):
    main.SESSIONS.clear()
    main.ANOMALIES.clear()
    main.circuit_breakers.prune_missing(set())
    monkeypatch.setattr(main.k8s_bridge, "upsert_shadow_policy", lambda s, pct: {"synced": True, "pct": pct})
    monkeypatch.setattr(main.k8s_bridge, "delete_shadow_policy", lambda sid: None)
    monkeypatch.setattr(main.k8s_bridge, "list_shadow_policies", lambda: None)


def test_session_a_opens_while_session_b_stays_active_and_vice_versa(monkeypatch):
    _reset(monkeypatch)
    sa = _sess("sess-a", "shadow-alpha", threshold=0.20)
    sb = _sess("sess-b", "shadow-beta", threshold=0.20)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    # Only shadow-alpha is failing (0.85); shadow-beta is healthy (0.02)
    async def fake_prom(query: str) -> float:
        if 'envoy_cluster_name="shadow-alpha"' in query:
            return 0.85
        if 'envoy_cluster_name="shadow-beta"' in query:
            return 0.02
        raise AssertionError(f"Unexpected un-scoped PromQL query: {query}")

    monkeypatch.setattr(main, "prom_instant_query", fake_prom)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["sess-a"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert main.SESSIONS["sess-a"]["circuit_breaker_active"] is True
    assert main.SESSIONS["sess-a"]["circuit_breaker"]["state"] == "OPEN"
    assert main.SESSIONS["sess-a"]["circuit_breaker"]["failure_count"] == 1

    assert main.SESSIONS["sess-b"]["status"] == "ACTIVE"
    assert main.SESSIONS["sess-b"]["circuit_breaker_active"] is False
    assert main.SESSIONS["sess-b"]["circuit_breaker"]["state"] == "CLOSED"
    assert main.SESSIONS["sess-b"]["circuit_breaker"]["failure_count"] == 0
    assert main.SESSIONS["sess-b"]["circuit_breaker"]["success_count"] == 1

    # Now re-activate A and fail ONLY B
    main.SESSIONS["sess-a"]["status"] = "ACTIVE"
    main.SESSIONS["sess-a"]["circuit_breaker_active"] = False
    main.SESSIONS["sess-a"]["circuit_breaker"] = main.circuit_breakers.reset(main.SESSIONS["sess-a"])

    async def fake_prom_b_fails(query: str) -> float:
        if 'envoy_cluster_name="shadow-alpha"' in query:
            return 0.01
        if 'envoy_cluster_name="shadow-beta"' in query:
            return 0.70
        return 0.0

    monkeypatch.setattr(main, "prom_instant_query", fake_prom_b_fails)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["sess-a"]["status"] == "ACTIVE"
    assert main.SESSIONS["sess-b"]["status"] == "CIRCUIT_BREAKER_TRIPPED"


def test_independent_thresholds_and_recovery():
    reg = CircuitBreakerRegistry()
    sa = _sess("strict-a", "shadow-a", threshold=0.10, cooldown=10.0, auto_recover=True)
    sb = _sess("tolerant-b", "shadow-b", threshold=0.50, cooldown=60.0, auto_recover=True)

    t_a, _ = reg.evaluate(sa, 0.25, now=100.0)
    t_b, _ = reg.evaluate(sb, 0.25, now=100.0)
    assert t_a == "TRIPPED"
    assert t_b == "UNCHANGED"

    # After 12s: A cooldown elapsed and error rate dropped -> A recovers; B untouched
    t_a2, d_a2 = reg.evaluate(sa, 0.01, now=112.0)
    assert t_a2 == "RECOVERED"
    assert d_a2["state"] == "CLOSED"

    # Unknown session never inherits A or B
    assert reg.get("nonexistent-session") is None


def test_concurrent_updates_and_watchdog_isolation(monkeypatch):
    _reset(monkeypatch)
    reg = CircuitBreakerRegistry()
    sessions = [_sess(f"conc-{i}", f"shadow-{i}", threshold=0.30) for i in range(6)]
    for s in sessions:
        reg.sync_from_session(s)

    def run_session(idx: int) -> None:
        s = sessions[idx]
        rate = 0.90 if idx % 2 == 0 else 0.05
        for step in range(25):
            reg.evaluate(s, rate, now=1000.0 + step)

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(run_session, i) for i in range(len(sessions))]
        for f in futs:
            f.result()

    for idx, s in enumerate(sessions):
        entry = reg.get(s["id"])
        assert entry is not None
        if idx % 2 == 0:
            assert entry.state == "OPEN"
            assert entry.failure_count == 25
            assert entry.success_count == 0
        else:
            assert entry.state == "CLOSED"
            assert entry.failure_count == 0
            assert entry.success_count == 25


def test_deletion_cleanup_restart_restore_and_metrics(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "primary-token-0123456789abcdef")
    security.refresh_tokens()

    sa = _sess("del-a", "shadow-del-a", threshold=0.15)
    sb = _sess("keep-b", "shadow-keep-b", threshold=0.40)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    async def fail_only_a(query: str) -> float:
        return 0.60 if 'shadow-del-a' in query else 0.01

    monkeypatch.setattr(main, "prom_instant_query", fail_only_a)
    asyncio.run(main.circuit_breaker_watchdog())

    # Restart simulation: fresh store reloads persisted isolated state
    reloaded = SessionStateStore(main.state_store.state_file)
    assert reloaded.sessions["del-a"]["circuit_breaker"]["state"] == "OPEN"
    assert reloaded.sessions["keep-b"]["circuit_breaker"]["state"] == "CLOSED"

    headers = {"Authorization": "Bearer primary-token-0123456789abcdef"}
    with TestClient(main.app) as client:
        # Metrics & HTTP SD reflect isolated state accurately
        metrics_txt = client.get("/metrics").text
        assert 'shadowcast_session_circuit_breaker_tripped{session_id="del-a"' in metrics_txt
        assert 'session_id="del-a",workspace="default",primary_host="del-a-primary.default.svc.cluster.local:8080",shadow_host="shadow-del-a.default.svc.cluster.local:8080"} 1' in metrics_txt
        assert 'session_id="keep-b",workspace="default",primary_host="keep-b-primary.default.svc.cluster.local:8080",shadow_host="shadow-keep-b.default.svc.cluster.local:8080"} 0' in metrics_txt

        targets = client.get("/api/v1/prometheus/targets").json()
        assert {t["labels"]["session_id"] for t in targets} == {"keep-b"}

        # Delete del-a -> registry cleaned up, keep-b unaffected
        assert client.delete("/api/v1/sessions/del-a", headers=headers).status_code == 200
        assert main.circuit_breakers.get("del-a") is None
        assert main.circuit_breakers.get("keep-b") is not None
        assert main.circuit_breakers.get("keep-b").state == "CLOSED"

        # Unknown session returns 404 without borrowing keep-b state
        assert client.get("/api/v1/sessions/unknown-expired", headers=headers).status_code == 404

    # Verify generated PromQL never uses global wildcard regex
    q_b = build_shadow_error_rate_query(sb)
    assert 'envoy_cluster_name="shadow-keep-b"' in q_b
    assert ".*" not in q_b
