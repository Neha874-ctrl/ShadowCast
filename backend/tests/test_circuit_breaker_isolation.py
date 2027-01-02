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

from app import main, security, telemetry  # noqa: E402
from app.circuit_breaker import (  # noqa: E402
    CircuitBreakerRegistry,
    build_diferencia_session_error_rate_query,
    build_shadow_error_rate_query,
    detect_shared_shadow_clusters,
)
from app.state_store import SessionStateStore  # noqa: E402


def _sess(
    sid: str,
    shadow_svc: str,
    threshold: float = 0.20,
    cooldown: float = 30.0,
    auto_recover: bool = False,
    status: str = "ACTIVE",
) -> dict:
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
        "circuit_breaker_active": status == "CIRCUIT_BREAKER_TRIPPED",
        "status": status,
        "prometheus_active": status == "ACTIVE",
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
    """Covers scenarios #1 and #2: independent clusters, one opens while other stays closed."""
    _reset(monkeypatch)
    sa = _sess("sess-a", "shadow-alpha", threshold=0.20)
    sb = _sess("sess-b", "shadow-beta", threshold=0.20)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    async def fake_prom(query: str) -> float | None:
        if 'envoy_cluster_name="shadow-alpha"' in query:
            return 0.85
        if 'envoy_cluster_name="shadow-beta"' in query:
            return 0.02
        raise AssertionError(f"Unexpected un-scoped PromQL query: {query}")

    monkeypatch.setattr(main, "prom_instant_query_optional", fake_prom)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["sess-a"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert main.SESSIONS["sess-a"]["circuit_breaker_active"] is True
    assert main.SESSIONS["sess-a"]["circuit_breaker"]["state"] == "OPEN"
    assert main.SESSIONS["sess-a"]["circuit_breaker"]["failure_count"] == 1
    assert main.SESSIONS["sess-a"]["circuit_breaker"]["attribution_status"] == "ISOLATED"

    assert main.SESSIONS["sess-b"]["status"] == "ACTIVE"
    assert main.SESSIONS["sess-b"]["circuit_breaker_active"] is False
    assert main.SESSIONS["sess-b"]["circuit_breaker"]["state"] == "CLOSED"
    assert main.SESSIONS["sess-b"]["circuit_breaker"]["failure_count"] == 0
    assert main.SESSIONS["sess-b"]["circuit_breaker"]["success_count"] == 1
    assert main.SESSIONS["sess-b"]["circuit_breaker"]["attribution_status"] == "ISOLATED"

    # Re-activate A and fail ONLY B
    main.SESSIONS["sess-a"]["status"] = "ACTIVE"
    main.SESSIONS["sess-a"]["circuit_breaker_active"] = False
    main.SESSIONS["sess-a"]["circuit_breaker"] = main.circuit_breakers.reset(main.SESSIONS["sess-a"])

    async def fake_prom_b_fails(query: str) -> float | None:
        if 'envoy_cluster_name="shadow-alpha"' in query:
            return 0.01
        if 'envoy_cluster_name="shadow-beta"' in query:
            return 0.70
        return 0.0

    monkeypatch.setattr(main, "prom_instant_query_optional", fake_prom_b_fails)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["sess-a"]["status"] == "ACTIVE"
    assert main.SESSIONS["sess-b"]["status"] == "CIRCUIT_BREAKER_TRIPPED"


def test_independent_thresholds_and_recovery():
    """Covers scenarios #3 and #8: independent cooldown/recovery and unknown session isolation."""
    reg = CircuitBreakerRegistry()
    sa = _sess("strict-a", "shadow-a", threshold=0.10, cooldown=10.0, auto_recover=True)
    sb = _sess("tolerant-b", "shadow-b", threshold=0.50, cooldown=60.0, auto_recover=True)
    sc = _sess("long-cd-c", "shadow-c", threshold=0.10, cooldown=60.0, auto_recover=True)

    t_a, _ = reg.evaluate(sa, 0.25, now=100.0)
    t_b, _ = reg.evaluate(sb, 0.25, now=100.0)
    t_c, _ = reg.evaluate(sc, 0.25, now=100.0)
    assert t_a == "TRIPPED"
    assert t_b == "UNCHANGED"
    assert t_c == "TRIPPED"

    # At t=112: A cooldown (10s) elapsed -> recovers; C cooldown (60s) NOT elapsed -> stays OPEN
    t_a2, d_a2 = reg.evaluate(sa, 0.01, now=112.0)
    t_c2, d_c2 = reg.evaluate(sc, 0.01, now=112.0)
    assert t_a2 == "RECOVERED"
    assert d_a2["state"] == "CLOSED"
    assert t_c2 == "UNCHANGED"
    assert d_c2["state"] == "OPEN"

    # At t=165: C finally recovers
    t_c3, d_c3 = reg.evaluate(sc, 0.01, now=165.0)
    assert t_c3 == "RECOVERED"
    assert d_c3["state"] == "CLOSED"

    # Unknown session never inherits A, B, or C
    assert reg.get("nonexistent-session") is None


def test_concurrent_updates_and_overlapping_watchdog_operations(monkeypatch):
    """Covers scenario #4: thread-safe registry updates and serialized overlapping watchdogs."""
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

    # Now test overlapping async watchdog runs cannot interleave or double-execute simultaneously.
    sa = _sess("wd-a", "shadow-wd-a", threshold=0.20)
    sb = _sess("wd-b", "shadow-wd-b", threshold=0.20)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    active_calls = 0
    max_concurrent = 0

    async def slow_prom(query: str) -> float | None:
        nonlocal active_calls, max_concurrent
        active_calls += 1
        max_concurrent = max(max_concurrent, active_calls)
        await asyncio.sleep(0.02)
        active_calls -= 1
        return 0.75 if "shadow-wd-a" in query else 0.02

    monkeypatch.setattr(main, "prom_instant_query_optional", slow_prom)

    async def run_overlapping():
        await asyncio.gather(
            main.circuit_breaker_watchdog(),
            main.circuit_breaker_watchdog(),
            main.circuit_breaker_watchdog(),
        )

    asyncio.run(run_overlapping())
    assert max_concurrent == 1
    assert main.SESSIONS["wd-a"]["circuit_breaker"]["state"] == "OPEN"
    # wd-a has auto_recover=False so once tripped on run 1, runs 2 & 3 do not re-evaluate it.
    assert main.SESSIONS["wd-a"]["circuit_breaker"]["failure_count"] == 1
    assert main.SESSIONS["wd-b"]["circuit_breaker"]["state"] == "CLOSED"
    assert main.SESSIONS["wd-b"]["circuit_breaker"]["success_count"] == 3


def test_deletion_cleanup_restart_restore_and_metrics(monkeypatch):
    """Covers scenarios #5, #6, and #8: mixed-state restart, deletion cleanup, metrics consistency, 404."""
    _reset(monkeypatch)
    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "primary-token-0123456789abcdef")
    security.refresh_tokens()

    sa = _sess("del-a", "shadow-del-a", threshold=0.15)
    sb = _sess("keep-b", "shadow-keep-b", threshold=0.40)
    sc = _sess("paused-c", "shadow-paused-c", threshold=0.25, status="PAUSED")
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.state_store.put_session(sc)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)
    main.circuit_breakers.sync_from_session(sc)

    async def fail_only_a(query: str) -> float | None:
        return 0.60 if "shadow-del-a" in query else 0.01

    monkeypatch.setattr(main, "prom_instant_query_optional", fail_only_a)
    asyncio.run(main.circuit_breaker_watchdog())

    # Restart simulation: fresh store reloads persisted mixed states accurately
    reloaded = SessionStateStore(main.state_store.state_file)
    assert reloaded.sessions["del-a"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert reloaded.sessions["del-a"]["circuit_breaker"]["state"] == "OPEN"
    assert reloaded.sessions["del-a"]["circuit_breaker"]["shadow_cluster"] == "shadow-del-a"
    assert reloaded.sessions["keep-b"]["status"] == "ACTIVE"
    assert reloaded.sessions["keep-b"]["circuit_breaker"]["state"] == "CLOSED"
    assert reloaded.sessions["paused-c"]["status"] == "PAUSED"
    assert reloaded.sessions["paused-c"]["circuit_breaker"]["state"] == "CLOSED"

    headers = {"Authorization": "Bearer primary-token-0123456789abcdef"}
    with TestClient(main.app) as client:
        # Metrics & HTTP SD reflect exact isolated circuit-breaker states
        metrics_txt = client.get("/metrics").text
        assert 'session_id="del-a",workspace="default",primary_host="del-a-primary.default.svc.cluster.local:8080",shadow_host="shadow-del-a.default.svc.cluster.local:8080"} 1' in metrics_txt
        assert 'session_id="keep-b",workspace="default",primary_host="keep-b-primary.default.svc.cluster.local:8080",shadow_host="shadow-keep-b.default.svc.cluster.local:8080"} 0' in metrics_txt
        assert 'session_id="paused-c",workspace="default",primary_host="paused-c-primary.default.svc.cluster.local:8080",shadow_host="shadow-paused-c.default.svc.cluster.local:8080"} 0' in metrics_txt

        targets = client.get("/api/v1/prometheus/targets").json()
        assert {t["labels"]["session_id"] for t in targets} == {"keep-b"}

        # Delete del-a -> registry cleaned up, keep-b & paused-c unaffected
        assert client.delete("/api/v1/sessions/del-a", headers=headers).status_code == 200
        assert main.circuit_breakers.get("del-a") is None
        assert main.circuit_breakers.get("keep-b") is not None
        assert main.circuit_breakers.get("keep-b").state == "CLOSED"
        assert main.circuit_breakers.get("paused-c") is not None

        # Unknown / expired session IDs return 404 without borrowing keep-b state
        assert client.get("/api/v1/sessions/unknown-expired", headers=headers).status_code == 404
        assert client.get("/api/v1/sessions/del-a", headers=headers).status_code == 404

    q_b = build_shadow_error_rate_query(sb)
    assert 'envoy_cluster_name="shadow-keep-b"' in q_b
    assert ".*" not in q_b


def test_shared_diferencia_cluster_ambiguous_prevents_cross_trip(monkeypatch):
    """Scenario #7a: shared Diferencia cluster WITHOUT session-scoped metrics refuses to cross-trip."""
    _reset(monkeypatch)
    sa = _sess("dif-a", "diferencia-service", threshold=0.20)
    sb = _sess("dif-b", "diferencia-service", threshold=0.20)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    shared = detect_shared_shadow_clusters([sa, sb])
    assert shared == {"diferencia-service": ["dif-a", "dif-b"]}

    seen_queries: list[str] = []

    async def prom_no_session_metric(query: str) -> float | None:
        seen_queries.append(query)
        # Simulate live cluster where diferencia_candidate_responses_total is not yet scraped.
        if "diferencia_candidate_responses_total" in query:
            return None
        # Even if cluster-level Envoy metric were 0.99, watchdog MUST NOT use it!
        return 0.99

    monkeypatch.setattr(main, "prom_instant_query_optional", prom_no_session_metric)
    asyncio.run(main.circuit_breaker_watchdog())

    assert all("diferencia_candidate_responses_total" in q for q in seen_queries)
    for sid, other in [("dif-a", "dif-b"), ("dif-b", "dif-a")]:
        sess = main.SESSIONS[sid]
        assert sess["status"] == "ACTIVE"
        assert sess["circuit_breaker_active"] is False
        assert sess["circuit_breaker"]["state"] == "CLOSED"
        assert sess["circuit_breaker"]["attribution_status"] == "SHARED_CLUSTER_AMBIGUOUS"
        assert sess["circuit_breaker"]["shared_with"] == [other]
        assert sess["circuit_breaker"]["failure_count"] == 0


def test_shared_diferencia_cluster_with_session_scoped_metrics_isolates(monkeypatch):
    """Scenario #7b: shared Diferencia cluster WITH session-scoped counter isolates genuinely."""
    _reset(monkeypatch)
    sa = _sess("dif-iso-a", "diferencia-service", threshold=0.20)
    sb = _sess("dif-iso-b", "diferencia-service", threshold=0.20)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    async def prom_session_scoped(query: str) -> float | None:
        assert "diferencia_candidate_responses_total" in query
        if 'session_id="dif-iso-a"' in query:
            return 0.90
        if 'session_id="dif-iso-b"' in query:
            return 0.01
        return None

    monkeypatch.setattr(main, "prom_instant_query_optional", prom_session_scoped)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["dif-iso-a"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert main.SESSIONS["dif-iso-a"]["circuit_breaker"]["state"] == "OPEN"
    assert main.SESSIONS["dif-iso-a"]["circuit_breaker"]["attribution_status"] == "SESSION_SCOPED_DIFERENCIA"
    assert main.SESSIONS["dif-iso-a"]["circuit_breaker"]["shared_with"] == ["dif-iso-b"]

    assert main.SESSIONS["dif-iso-b"]["status"] == "ACTIVE"
    assert main.SESSIONS["dif-iso-b"]["circuit_breaker"]["state"] == "CLOSED"
    assert main.SESSIONS["dif-iso-b"]["circuit_breaker"]["attribution_status"] == "SESSION_SCOPED_DIFERENCIA"
    assert main.SESSIONS["dif-iso-b"]["circuit_breaker"]["failure_count"] == 0

    q_a = build_diferencia_session_error_rate_query(sa)
    assert 'session_id="dif-iso-a"' in q_a
    assert 'status_class=~"5xx|error"' in q_a


def test_shadow_cluster_change_resets_previous_breaker_state():
    """Changing a session's shadow_url clears old cluster's counters and OPEN state."""
    reg = CircuitBreakerRegistry()
    s = _sess("migrate-1", "old-shadow", threshold=0.20)
    t1, d1 = reg.evaluate(s, 0.95, now=500.0)
    assert t1 == "TRIPPED"
    assert d1["state"] == "OPEN"
    assert d1["failure_count"] == 1
    assert d1["shadow_cluster"] == "old-shadow"

    # Point session at a brand-new healthy shadow service
    s["shadow_url"] = "http://new-shadow.default.svc.cluster.local:8080/"
    t2, d2 = reg.evaluate(s, 0.02, now=505.0)
    assert t2 == "RECOVERED"
    assert d2["state"] == "CLOSED"
    assert d2["failure_count"] == 0
    assert d2["consecutive_failures"] == 0
    assert d2["success_count"] == 1
    assert d2["opened_at"] is None
    assert d2["shadow_cluster"] == "new-shadow"


def test_missing_telemetry_preserves_state_and_metrics_api_match(monkeypatch):
    """Prometheus outage (None) must not increment fake successes; metrics API stays aligned."""
    _reset(monkeypatch)
    sa = _sess("missing-prom", "shadow-quiet", threshold=0.20)
    main.state_store.put_session(sa)
    main.circuit_breakers.sync_from_session(sa)

    async def prom_down(_query: str) -> float | None:
        return None

    monkeypatch.setattr(main, "prom_instant_query_optional", prom_down)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["missing-prom"]["circuit_breaker"]["success_count"] == 0
    assert main.SESSIONS["missing-prom"]["circuit_breaker"]["failure_count"] == 0

    # Verify collect_session_metrics scopes by exact shadow cluster (not hardcoded diferencia-service)
    queries_seen: list[str] = []

    async def capture_prom(q: str) -> float:
        queries_seen.append(q)
        return 0.0

    monkeypatch.setattr(telemetry, "prom_instant_query", capture_prom)
    sa["circuit_breaker"] = {"state": "CLOSED", "attribution_status": "ISOLATED"}
    result = asyncio.run(telemetry.collect_session_metrics(sa, window_sec=60))
    assert any('envoy_cluster_name="shadow-quiet"' in q for q in queries_seen)
    assert not any('envoy_cluster_name="diferencia-service"' in q for q in queries_seen)
    assert result["delta"]["circuit_breaker_state"] == "CLOSED"
    assert result["delta"]["attribution_status"] == "ISOLATED"
