"""Comprehensive tests for circuit-breaker isolation, state machine, concurrency, and recovery."""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest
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
    half_open_probe_percentage,
)
from app.state_store import SessionStateStore  # noqa: E402


def _sess(
    sid: str,
    shadow_svc: str,
    threshold: float = 0.20,
    recovery_threshold: float | None = None,
    cooldown: float = 30.0,
    auto_recover: bool = False,
    min_samples: int = 5,
    rec_required: int = 2,
    max_metric_age: float = 30.0,
    status: str = "ACTIVE",
    mirror_pct: int = 25,
) -> dict:
    return {
        "id": sid,
        "workspace": "default",
        "name": sid,
        "primary_url": f"http://{sid}-primary.default.svc.cluster.local:8080/",
        "shadow_url": f"http://{shadow_svc}.default.svc.cluster.local:8080/",
        "mirror_percentage": mirror_pct,
        "inject_shadow_header": True,
        "strip_auth_headers": True,
        "circuit_breaker_threshold": threshold,
        "circuit_breaker_recovery_threshold": recovery_threshold if recovery_threshold is not None else round(threshold * 0.5, 4),
        "circuit_breaker_min_samples": min_samples,
        "circuit_breaker_recovery_successes_required": rec_required,
        "circuit_breaker_max_metric_age_seconds": max_metric_age,
        "circuit_breaker_cooldown_seconds": cooldown,
        "circuit_breaker_auto_recover": auto_recover,
        "circuit_breaker_active": status == "CIRCUIT_BREAKER_TRIPPED",
        "status": status,
        "prometheus_active": status in {"ACTIVE", "CIRCUIT_BREAKER_HALF_OPEN"},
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
    """Independent clusters: A opens while B stays closed, then B opens while A stays closed."""
    _reset(monkeypatch)
    sa = _sess("sess-a", "shadow-alpha", threshold=0.20)
    sb = _sess("sess-b", "shadow-beta", threshold=0.20)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    now_ts = time.time()

    async def fake_prom(query: str) -> tuple[float, float] | None:
        if "increase(" in query:
            return (now_ts, 20.0)
        if 'envoy_cluster_name="shadow-alpha"' in query:
            return (now_ts, 0.85)
        if 'envoy_cluster_name="shadow-beta"' in query:
            return (now_ts, 0.02)
        raise AssertionError(f"Unexpected un-scoped PromQL query: {query}")

    monkeypatch.setattr(main, "prom_instant_sample_optional", fake_prom)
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

    # Re-activate A and fail ONLY B
    main.SESSIONS["sess-a"]["status"] = "ACTIVE"
    main.SESSIONS["sess-a"]["circuit_breaker_active"] = False
    main.SESSIONS["sess-a"]["circuit_breaker"] = main.circuit_breakers.reset(main.SESSIONS["sess-a"])

    async def fake_prom_b_fails(query: str) -> tuple[float, float] | None:
        if "increase(" in query:
            return (now_ts, 20.0)
        if 'envoy_cluster_name="shadow-alpha"' in query:
            return (now_ts, 0.01)
        if 'envoy_cluster_name="shadow-beta"' in query:
            return (now_ts, 0.70)
        return (now_ts, 0.0)

    monkeypatch.setattr(main, "prom_instant_sample_optional", fake_prom_b_fails)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["sess-a"]["status"] == "ACTIVE"
    assert main.SESSIONS["sess-b"]["status"] == "CIRCUIT_BREAKER_TRIPPED"


@pytest.mark.parametrize(
    "start_state,err_rate,sample_count,sample_age,cooldown_elapsed,expected_transition,expected_state,expected_skip",
    [
        # CLOSED transitions
        ("CLOSED", 0.30, 10.0, 2.0, False, "TRIPPED", "OPEN", None),
        ("CLOSED", 0.19, 10.0, 2.0, False, "UNCHANGED", "CLOSED", None),
        ("CLOSED", 0.90, 2.0, 2.0, False, "UNCHANGED", "CLOSED", "insufficient_samples"),
        ("CLOSED", 0.90, 10.0, 120.0, False, "UNCHANGED", "CLOSED", "stale_metric"),
        ("CLOSED", None, None, None, False, "UNCHANGED", "CLOSED", "missing_telemetry"),
        # OPEN transitions
        ("OPEN", 0.01, 10.0, 2.0, False, "UNCHANGED", "OPEN", None),
        ("OPEN", None, None, None, True, "HALF_OPEN", "HALF_OPEN", None),
        ("OPEN", 0.05, 10.0, 2.0, True, "HALF_OPEN", "HALF_OPEN", None),  # needs 2 successes to close
        ("OPEN", 0.15, 10.0, 2.0, True, "TRIPPED", "OPEN", None),  # > recovery_threshold (0.10) reopens
        # HALF_OPEN transitions
        ("HALF_OPEN", 0.05, 10.0, 2.0, True, "UNCHANGED", "HALF_OPEN", None),  # 1st of 2 healthy probes
        ("HALF_OPEN", 0.15, 10.0, 2.0, True, "TRIPPED", "OPEN", None),  # hysteresis reopen between 0.10 and 0.20
        ("HALF_OPEN", 0.90, 1.0, 2.0, True, "UNCHANGED", "HALF_OPEN", "insufficient_samples"),
        ("HALF_OPEN", 0.90, 10.0, 99.0, True, "UNCHANGED", "HALF_OPEN", "stale_metric"),
    ],
)
def test_state_machine_table_driven(
    start_state,
    err_rate,
    sample_count,
    sample_age,
    cooldown_elapsed,
    expected_transition,
    expected_state,
    expected_skip,
):
    reg = CircuitBreakerRegistry()
    status_map = {
        "CLOSED": "ACTIVE",
        "OPEN": "CIRCUIT_BREAKER_TRIPPED",
        "HALF_OPEN": "CIRCUIT_BREAKER_HALF_OPEN",
    }
    now = 1000.0
    sess = _sess(
        "sm-1",
        "shadow-sm",
        threshold=0.20,
        recovery_threshold=0.10,
        cooldown=30.0,
        auto_recover=True,
        min_samples=5,
        rec_required=2,
        max_metric_age=30.0,
        status=status_map[start_state],
    )
    sess["circuit_breaker"] = {
        "state": start_state,
        "opened_at": (now - 45.0) if (start_state == "OPEN" and cooldown_elapsed) else (now - 5.0 if start_state == "OPEN" else None),
        "half_open_successes": 0,
    }
    reg.sync_from_session(sess)

    sample_ts = (now - sample_age) if sample_age is not None else None
    transition, entry = reg.evaluate(
        sess,
        err_rate,
        now=now,
        sample_count=sample_count,
        sample_timestamp=sample_ts,
    )
    assert transition == expected_transition
    assert entry["state"] == expected_state
    assert entry["last_skip_reason"] == expected_skip


def test_full_recovery_cycle_hysteresis_and_repeated_crossings():
    """Verify CLOSED -> OPEN -> HALF_OPEN -> OPEN (fail during recovery) -> HALF_OPEN -> CLOSED -> OPEN."""
    reg = CircuitBreakerRegistry()
    sa = _sess("strict-a", "shadow-a", threshold=0.20, recovery_threshold=0.10, cooldown=10.0, auto_recover=True, rec_required=2)
    sb = _sess("tolerant-b", "shadow-b", threshold=0.50, recovery_threshold=0.25, cooldown=60.0, auto_recover=True, rec_required=2)

    # Trip A only (B stays closed at 0.25)
    t_a, _ = reg.evaluate(sa, 0.25, now=100.0, sample_count=10.0, sample_timestamp=100.0)
    t_b, _ = reg.evaluate(sb, 0.25, now=100.0, sample_count=10.0, sample_timestamp=100.0)
    assert t_a == "TRIPPED"
    assert t_b == "UNCHANGED"

    # Cooldown elapses with missing telemetry -> transitions OPEN -> HALF_OPEN (avoids 0%-mirror deadlock)
    t_a2, d_a2 = reg.evaluate(sa, None, now=111.0)
    assert t_a2 == "HALF_OPEN"
    assert d_a2["state"] == "HALF_OPEN"

    # One healthy probe (0.05 <= 0.10) keeps it HALF_OPEN (1/2)
    t_a3, d_a3 = reg.evaluate(sa, 0.05, now=115.0, sample_count=10.0, sample_timestamp=115.0)
    assert t_a3 == "UNCHANGED"
    assert d_a3["state"] == "HALF_OPEN"
    assert d_a3["half_open_successes"] == 1

    # Failure in recovery band (0.15 > recovery_threshold 0.10) immediately reopens & resets cooldown
    t_a4, d_a4 = reg.evaluate(sa, 0.15, now=118.0, sample_count=10.0, sample_timestamp=118.0)
    assert t_a4 == "TRIPPED"
    assert d_a4["state"] == "OPEN"
    assert d_a4["half_open_successes"] == 0
    assert d_a4["opened_at"] == 118.0

    # At t=125 cooldown (10s from 118) NOT elapsed yet
    t_a5, d_a5 = reg.evaluate(sa, 0.02, now=125.0, sample_count=10.0, sample_timestamp=125.0)
    assert t_a5 == "UNCHANGED"
    assert d_a5["state"] == "OPEN"

    # At t=130 cooldown elapsed -> HALF_OPEN with 1st healthy probe counted
    t_a6, d_a6 = reg.evaluate(sa, 0.02, now=130.0, sample_count=10.0, sample_timestamp=130.0)
    assert t_a6 == "HALF_OPEN"
    assert d_a6["half_open_successes"] == 1

    # 2nd consecutive healthy probe closes breaker
    t_a7, d_a7 = reg.evaluate(sa, 0.01, now=135.0, sample_count=10.0, sample_timestamp=135.0)
    assert t_a7 == "RECOVERED"
    assert d_a7["state"] == "CLOSED"
    assert d_a7["consecutive_failures"] == 0

    # Repeated threshold crossing trips A again independently of B
    t_a8, d_a8 = reg.evaluate(sa, 0.60, now=140.0, sample_count=10.0, sample_timestamp=140.0)
    assert t_a8 == "TRIPPED"
    assert d_a8["state"] == "OPEN"
    assert reg.get("tolerant-b").state == "CLOSED"
    assert reg.get("nonexistent-session") is None


def test_concurrent_updates_and_overlapping_watchdog_operations(monkeypatch):
    """Thread-safe registry updates, lock-free K8s calls, and serialized overlapping watchdogs."""
    _reset(monkeypatch)
    reg = CircuitBreakerRegistry()
    sessions = [_sess(f"conc-{i}", f"shadow-{i}", threshold=0.30) for i in range(6)]
    for s in sessions:
        reg.sync_from_session(s)

    def run_session(idx: int) -> None:
        s = sessions[idx]
        rate = 0.90 if idx % 2 == 0 else 0.05
        for step in range(25):
            reg.evaluate(s, rate, now=1000.0 + step, sample_count=10.0, sample_timestamp=1000.0 + step)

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

    # Verify overlapping watchdog runs serialize cleanly and never hold state_store._lock during K8s sync.
    sa = _sess("wd-a", "shadow-wd-a", threshold=0.20)
    sb = _sess("wd-b", "shadow-wd-b", threshold=0.20)
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    active_calls = 0
    max_concurrent = 0
    k8s_called_unlocked = False

    def spy_upsert(snap, pct):
        nonlocal k8s_called_unlocked

        def check_lock_free() -> bool:
            acquired = main.state_store._lock.acquire(blocking=False)
            if acquired:
                main.state_store._lock.release()
            return acquired

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as tp:
            k8s_called_unlocked = tp.submit(check_lock_free).result()
        return {"synced": True, "pct": pct}

    monkeypatch.setattr(main.k8s_bridge, "upsert_shadow_policy", spy_upsert)

    async def slow_prom(query: str) -> tuple[float, float] | None:
        nonlocal active_calls, max_concurrent
        active_calls += 1
        max_concurrent = max(max_concurrent, active_calls)
        await asyncio.sleep(0.02)
        active_calls -= 1
        ts = time.time()
        if "increase(" in query:
            return (ts, 20.0)
        return (ts, 0.75 if "shadow-wd-a" in query else 0.02)

    monkeypatch.setattr(main, "prom_instant_sample_optional", slow_prom)

    async def run_overlapping():
        await asyncio.gather(
            main.circuit_breaker_watchdog(),
            main.circuit_breaker_watchdog(),
            main.circuit_breaker_watchdog(),
        )

    asyncio.run(run_overlapping())
    assert max_concurrent == 1
    assert k8s_called_unlocked is True
    assert main.SESSIONS["wd-a"]["circuit_breaker"]["state"] == "OPEN"
    assert main.SESSIONS["wd-a"]["circuit_breaker"]["failure_count"] == 1
    assert main.SESSIONS["wd-b"]["circuit_breaker"]["state"] == "CLOSED"
    assert main.SESSIONS["wd-b"]["circuit_breaker"]["success_count"] == 3


def test_concurrent_session_create_and_delete(monkeypatch):
    """Concurrent API creates/deletes must not corrupt registry or resurrect deleted entries."""
    _reset(monkeypatch)
    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "primary-token-0123456789abcdef")
    security.refresh_tokens()
    svcs = [
        {"name": f"order-{i}", "namespace": "default", "ports": [8080]}
        for i in range(10)
    ] + [
        {"name": f"shadow-{i}", "namespace": "default", "ports": [8080]}
        for i in range(10)
    ]
    monkeypatch.setattr(main.k8s_bridge, "list_cluster_services", lambda: svcs)
    headers = {"Authorization": "Bearer primary-token-0123456789abcdef"}

    with TestClient(main.app) as client:
        def create_and_delete(idx: int) -> str:
            resp = client.post(
                "/api/v1/sessions",
                headers=headers,
                json={
                    "name": f"race-{idx}",
                    "primary_url": f"http://order-{idx}.default.svc.cluster.local:8080/",
                    "shadow_url": f"http://shadow-{idx}.default.svc.cluster.local:8080/",
                    "mirror_percentage": 20,
                },
            )
            assert resp.status_code == 201
            sid = resp.json()["id"]
            if idx % 2 == 0:
                d = client.delete(f"/api/v1/sessions/{sid}", headers=headers)
                assert d.status_code == 200
            return sid

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            sids = list(pool.map(create_and_delete, range(10)))

    for idx, sid in enumerate(sids):
        if idx % 2 == 0:
            assert sid not in main.SESSIONS
            assert main.circuit_breakers.get(sid) is None
        else:
            assert sid in main.SESSIONS
            assert main.circuit_breakers.get(sid) is not None


def test_deletion_cleanup_restart_restore_manual_reset_and_orphans(monkeypatch):
    """Verify mixed-state restart (OPEN/HALF_OPEN/CLOSED/PAUSED), orphan handling, manual reset, metrics."""
    _reset(monkeypatch)
    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "primary-token-0123456789abcdef")
    security.refresh_tokens()

    sa = _sess("del-a", "shadow-del-a", threshold=0.15)
    sb = _sess("keep-b", "shadow-keep-b", threshold=0.40)
    sc = _sess("paused-c", "shadow-paused-c", threshold=0.25, status="PAUSED")
    sd = _sess("half-d", "shadow-half-d", threshold=0.20, status="CIRCUIT_BREAKER_HALF_OPEN")
    sd["circuit_breaker"] = {"state": "HALF_OPEN", "half_open_successes": 1}
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.state_store.put_session(sc)
    main.state_store.put_session(sd)
    for s in (sa, sb, sc, sd):
        main.circuit_breakers.sync_from_session(s)

    now_ts = time.time()

    async def fail_only_a(query: str) -> tuple[float, float] | None:
        if "increase(" in query:
            return (now_ts, 20.0)
        return (now_ts, 0.60 if "shadow-del-a" in query else 0.01)

    monkeypatch.setattr(main, "prom_instant_sample_optional", fail_only_a)
    asyncio.run(main.circuit_breaker_watchdog())

    # Restart simulation: fresh store reloads persisted mixed states accurately
    reloaded = SessionStateStore(main.state_store.state_file)
    assert reloaded.sessions["del-a"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert reloaded.sessions["del-a"]["circuit_breaker"]["state"] == "OPEN"
    assert reloaded.sessions["keep-b"]["status"] == "ACTIVE"
    assert reloaded.sessions["paused-c"]["status"] == "PAUSED"
    assert reloaded.sessions["half-d"]["status"] == "ACTIVE"  # closed by 2nd healthy probe above
    assert reloaded.sessions["half-d"]["circuit_breaker"]["state"] == "CLOSED"

    # Orphaned policy check: CR vanished while del-a is OPEN -> stays OPEN and flags missing CR
    reloaded.reconcile_with_k8s({"keep-b": {"spec": {"mirrorPercentage": 25}}})
    assert reloaded.sessions["del-a"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert reloaded.sessions["del-a"]["k8s_sync"]["reason"] == "missing_shadowpolicy_after_restart"
    assert reloaded.sessions["half-d"]["status"] == "INITIALIZED"
    assert reloaded.sessions["half-d"]["prometheus_active"] is False

    headers = {"Authorization": "Bearer primary-token-0123456789abcdef"}
    with TestClient(main.app) as client:
        # Manual reset endpoint restores del-a without disturbing keep-b
        reset_resp = client.post("/api/v1/sessions/del-a/circuit-breaker/reset", headers=headers)
        assert reset_resp.status_code == 200
        assert reset_resp.json()["status"] == "ACTIVE"
        assert reset_resp.json()["circuit_breaker"]["state"] == "CLOSED"

        # Half-open metric exposure
        assert half_open_probe_percentage({"mirror_percentage": 50}) == 10
        assert half_open_probe_percentage({"mirror_percentage": 5}) == 5
        assert half_open_probe_percentage({"mirror_percentage": 0}) == 0

        # Delete del-a -> registry cleaned up, keep-b unaffected
        assert client.delete("/api/v1/sessions/del-a", headers=headers).status_code == 200
        assert main.circuit_breakers.get("del-a") is None
        assert main.circuit_breakers.get("keep-b") is not None
        assert main.circuit_breakers.get("keep-b").state == "CLOSED"

        # Unknown / expired session IDs return 404 without borrowing keep-b state
        assert client.get("/api/v1/sessions/unknown-expired", headers=headers).status_code == 404
        assert client.post("/api/v1/sessions/del-a/circuit-breaker/reset", headers=headers).status_code == 404

    q_b = build_shadow_error_rate_query(sb)
    assert 'envoy_cluster_name="shadow-keep-b"' in q_b
    assert ".*" not in q_b


def test_shared_diferencia_cluster_ambiguous_prevents_cross_trip(monkeypatch):
    """Shared Diferencia cluster WITHOUT session-scoped metrics refuses to cross-trip."""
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

    async def prom_no_session_metric(query: str) -> tuple[float, float] | None:
        seen_queries.append(query)
        if "diferencia_candidate_responses_total" in query:
            return None
        return (time.time(), 0.99)

    monkeypatch.setattr(main, "prom_instant_sample_optional", prom_no_session_metric)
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


def test_shared_diferencia_cluster_with_session_scoped_metrics_full_isolation(monkeypatch):
    """Shared Diferencia cluster WITH session-scoped counter isolates trip AND independent recovery."""
    _reset(monkeypatch)
    sa = _sess("dif-iso-a", "diferencia-service", threshold=0.20, recovery_threshold=0.10, cooldown=0.0, auto_recover=True, rec_required=1)
    sb = _sess("dif-iso-b", "diferencia-service", threshold=0.20, recovery_threshold=0.10, cooldown=0.0, auto_recover=True, rec_required=1)
    for s in (sa, sb):
        s["k8s_sync"] = {
            "synced": True,
            "resolvedSourceCluster": f"{s['id']}-primary",
            "resolvedShadowCluster": "diferencia-service",
            "mergedCatchAllRoute": False,
        }
    main.state_store.put_session(sa)
    main.state_store.put_session(sb)
    main.circuit_breakers.sync_from_session(sa)
    main.circuit_breakers.sync_from_session(sb)

    # Tick 1: A failing (0.90), B healthy (0.01)
    async def prom_a_failing(query: str) -> tuple[float, float] | None:
        assert "diferencia_candidate_responses_total" in query
        ts = time.time()
        if "increase(" in query:
            return (ts, 20.0)
        if 'session_id="dif-iso-a"' in query:
            return (ts, 0.90)
        if 'session_id="dif-iso-b"' in query:
            return (ts, 0.01)
        return None

    monkeypatch.setattr(main, "prom_instant_sample_optional", prom_a_failing)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["dif-iso-a"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert main.SESSIONS["dif-iso-a"]["circuit_breaker"]["state"] == "OPEN"
    assert main.SESSIONS["dif-iso-a"]["circuit_breaker"]["attribution_status"] == "SESSION_SCOPED_DIFERENCIA"
    assert main.SESSIONS["dif-iso-b"]["status"] == "ACTIVE"
    assert main.SESSIONS["dif-iso-b"]["circuit_breaker"]["state"] == "CLOSED"

    # Tick 2: A recovers (0.01 <= 0.10, cooldown=0, rec_required=1); B stays healthy & ACTIVE
    async def prom_both_healthy(query: str) -> tuple[float, float] | None:
        ts = time.time()
        if "increase(" in query:
            return (ts, 20.0)
        return (ts, 0.01)

    monkeypatch.setattr(main, "prom_instant_sample_optional", prom_both_healthy)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["dif-iso-a"]["status"] == "ACTIVE"
    assert main.SESSIONS["dif-iso-a"]["circuit_breaker"]["state"] == "CLOSED"
    assert main.SESSIONS["dif-iso-b"]["status"] == "ACTIVE"

    q_a = build_diferencia_session_error_rate_query(sa)
    assert 'session_id="dif-iso-a"' in q_a
    assert 'status_class=~"5xx|error"' in q_a


def test_shadow_cluster_change_resets_previous_breaker_state():
    """Changing a session's shadow_url clears old cluster's counters and OPEN state."""
    reg = CircuitBreakerRegistry()
    s = _sess("migrate-1", "old-shadow", threshold=0.20)
    t1, d1 = reg.evaluate(s, 0.95, now=500.0, sample_count=10.0, sample_timestamp=500.0)
    assert t1 == "TRIPPED"
    assert d1["state"] == "OPEN"
    assert d1["failure_count"] == 1
    assert d1["shadow_cluster"] == "old-shadow"

    s["shadow_url"] = "http://new-shadow.default.svc.cluster.local:8080/"
    t2, d2 = reg.evaluate(s, 0.02, now=505.0, sample_count=10.0, sample_timestamp=505.0)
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

    async def prom_down(_query: str) -> tuple[float, float] | None:
        return None

    monkeypatch.setattr(main, "prom_instant_sample_optional", prom_down)
    asyncio.run(main.circuit_breaker_watchdog())

    assert main.SESSIONS["missing-prom"]["circuit_breaker"]["success_count"] == 0
    assert main.SESSIONS["missing-prom"]["circuit_breaker"]["failure_count"] == 0
    assert main.SESSIONS["missing-prom"]["circuit_breaker"]["last_skip_reason"] == "missing_telemetry"

    queries_seen: list[str] = []

    async def capture_prom(q: str) -> float:
        queries_seen.append(q)
        return 0.0

    monkeypatch.setattr(telemetry, "prom_instant_query", capture_prom)
    sa["circuit_breaker"] = {"state": "HALF_OPEN", "attribution_status": "ISOLATED"}
    result = asyncio.run(telemetry.collect_session_metrics(sa, window_sec=60))
    assert any('envoy_cluster_name="shadow-quiet"' in q for q in queries_seen)
    assert not any('envoy_cluster_name="diferencia-service"' in q for q in queries_seen)
    assert result["delta"]["circuit_breaker_status"] == "HALF_OPEN"
    assert result["delta"]["circuit_breaker_state"] == "HALF_OPEN"
    assert result["delta"]["attribution_status"] == "ISOLATED"


def test_canonical_cluster_identity_sync_pending_and_rename(monkeypatch):
    """Issue #2: consume operator status.resolvedShadowCluster; fail safely when missing."""
    _reset(monkeypatch)
    # Synced to K8s but operator has NOT populated status.resolvedShadowCluster yet
    sa = _sess("k8s-pend", "shadow-shared", threshold=0.20)
    sa["k8s_sync"] = {"synced": True, "crd_name": "k8s-pend"}
    main.state_store.put_session(sa)
    main.circuit_breakers.sync_from_session(sa)

    called_prom = False

    async def should_not_guess_prom(_query: str):
        nonlocal called_prom
        called_prom = True
        return (time.time(), 0.99)

    monkeypatch.setattr(main.k8s_bridge, "list_shadow_policies", lambda: {
        "k8s-pend": {"metadata": {"name": "k8s-pend"}, "status": {"active": False}},
    })
    monkeypatch.setattr(main, "prom_instant_sample_optional", should_not_guess_prom)
    asyncio.run(main.circuit_breaker_watchdog())

    assert called_prom is False
    assert main.SESSIONS["k8s-pend"]["status"] == "ACTIVE"
    assert main.SESSIONS["k8s-pend"]["circuit_breaker"]["attribution_status"] == "PENDING_CLUSTER_IDENTITY"
    assert main.SESSIONS["k8s-pend"]["circuit_breaker"]["last_skip_reason"] == "pending_cluster_identity"

    # Now operator publishes the disambiguated canonical cluster identity -> watchdog uses THAT exact name
    queried: list[str] = []

    async def capture_canonical(query: str):
        queried.append(query)
        ts = time.time()
        if "increase(" in query:
            return (ts, 20.0)
        return (ts, 0.85)

    monkeypatch.setattr(main.k8s_bridge, "list_shadow_policies", lambda: {
        "k8s-pend": {
            "metadata": {"name": "k8s-pend"},
            "status": {
                "active": True,
                "resolvedSourceCluster": "src-a",
                "resolvedShadowCluster": "shadow-shared--default-k8s-pend",
                "mergedCatchAllRoute": False,
            },
        },
    })
    monkeypatch.setattr(main, "prom_instant_sample_optional", capture_canonical)
    asyncio.run(main.circuit_breaker_watchdog())

    assert any('envoy_cluster_name="shadow-shared--default-k8s-pend"' in q for q in queried)
    assert main.SESSIONS["k8s-pend"]["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert main.SESSIONS["k8s-pend"]["circuit_breaker"]["shadow_cluster"] == "shadow-shared--default-k8s-pend"


def test_merged_catch_all_route_never_uses_ambiguous_diferencia_default(monkeypatch):
    """Issue #3: merged catch-all policies sharing one cluster must mark SHARED_CLUSTER_AMBIGUOUS."""
    _reset(monkeypatch)
    sa = _sess("mc-a", "shared-dif", threshold=0.20)
    sb = _sess("mc-b", "shared-dif", threshold=0.20)
    for s in (sa, sb):
        s["k8s_sync"] = {
            "synced": True,
            "resolvedSourceCluster": "shared-src",
            "resolvedShadowCluster": "shared-dif",
            "mergedCatchAllRoute": True,
        }
        main.state_store.put_session(s)
        main.circuit_breakers.sync_from_session(s)

    called = False

    async def prom_should_not_run(_q: str):
        nonlocal called
        called = True
        return (time.time(), 0.99)

    monkeypatch.setattr(main, "prom_instant_sample_optional", prom_should_not_run)
    asyncio.run(main.circuit_breaker_watchdog())

    assert called is False
    for sid in ("mc-a", "mc-b"):
        assert main.SESSIONS[sid]["status"] == "ACTIVE"
        assert main.SESSIONS[sid]["circuit_breaker"]["attribution_status"] == "SHARED_CLUSTER_AMBIGUOUS"
