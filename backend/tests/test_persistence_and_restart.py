"""Tests for Problem #8 (atomic concurrent JSON persistence) and Problem #9 (restart consistency)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

_TMP_DIR = tempfile.mkdtemp(prefix="shadowcast-persist-tests-")
os.environ["SHADOWCAST_DATA_DIR"] = _TMP_DIR
os.environ["SHADOWCAST_ENV"] = "production"
os.environ["SHADOWCAST_DEV_MODE"] = "0"
os.environ["SHADOWCAST_API_TOKEN"] = "a" * 32

from app import main, security  # noqa: E402
from app.state_store import SessionStateStore, is_session_actively_mirroring, session_state_code  # noqa: E402


def _make_session(sid: str, status: str = "ACTIVE", pct: int = 25, **extra) -> dict:
    base = {
        "id": sid,
        "workspace": "default",
        "name": sid,
        "primary_url": "http://order-service.default.svc.cluster.local:8080/",
        "shadow_url": "http://shadow-service.default.svc.cluster.local:8080/",
        "mirror_percentage": pct,
        "inject_shadow_header": True,
        "strip_auth_headers": True,
        "circuit_breaker_threshold": 0.2,
        "circuit_breaker_active": False,
        "status": status,
        "prometheus_active": status == "ACTIVE",
        "grafana_url": None,
    }
    base.update(extra)
    return base


def test_atomic_save_permissions_and_no_leftover_tmp(tmp_path: Path):
    sf = tmp_path / "sessions.json"
    store = SessionStateStore(sf)
    store.put_session(_make_session("sc-a-1", mirror_percentage=30))

    assert sf.exists()
    mode = stat.S_IMODE(sf.stat().st_mode)
    assert mode == 0o600
    assert list(tmp_path.glob("*.tmp")) == []

    raw = json.loads(sf.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    assert raw["revision"] == 1
    assert raw["sessions"]["sc-a-1"]["mirror_percentage"] == 30


def test_concurrent_json_writes_do_not_corrupt_or_lose_sessions(tmp_path: Path):
    sf = tmp_path / "sessions.json"
    store = SessionStateStore(sf)

    def worker(idx: int) -> None:
        store.put_session(_make_session(f"sc-worker-{idx}", mirror_percentage=(idx % 100)))

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(worker, i) for i in range(40)]
        for f in futs:
            f.result()

    # Reload from disk into a fresh store instance to prove durability & valid JSON.
    reloaded = SessionStateStore(sf)
    assert len(reloaded.sessions) == 40
    assert reloaded.revision == 40
    assert reloaded.last_corrupt_backup is None
    assert list(tmp_path.glob("*.tmp")) == []


def test_corrupt_json_is_backed_up_not_silently_dropped(tmp_path: Path):
    sf = tmp_path / "sessions.json"
    sf.write_text("{truncated json!!!", encoding="utf-8")

    store = SessionStateStore(sf)
    assert store.sessions == {}
    assert store.last_corrupt_backup is not None
    backup = Path(store.last_corrupt_backup)
    assert backup.exists()
    assert backup.read_text(encoding="utf-8") == "{truncated json!!!"


def test_invariant_normalization_prevents_metrics_and_sd_split_brain(tmp_path: Path):
    sf = tmp_path / "sessions.json"
    sf.write_text(
        json.dumps({
            "sessions": {
                "sc-trip": _make_session(
                    "sc-trip",
                    status="ACTIVE",
                    circuit_breaker_active=True,
                    prometheus_active=True,
                    grafana_url="http://localhost:3000/d/shadowcast-live?var-primary_host=order-service.default.svc.cluster.local:8080",
                ),
                "sc-pause": _make_session("sc-pause", status="PAUSED", prometheus_active=True, mirror_percentage=150),
            },
            "anomalies": [],
        }),
        encoding="utf-8",
    )

    store = SessionStateStore(sf)
    trip = store.sessions["sc-trip"]
    assert trip["status"] == "CIRCUIT_BREAKER_TRIPPED"
    assert trip["prometheus_active"] is False
    assert session_state_code(trip) == 3
    assert is_session_actively_mirroring(trip) is False
    assert "var-primary_host=order-service" in trip["grafana_url"]
    assert "var-shadow_host=diferencia-service" in trip["grafana_url"]

    pause = store.sessions["sc-pause"]
    assert pause["prometheus_active"] is False
    assert pause["mirror_percentage"] == 100


def test_restart_reconcile_with_k8s_keeps_sessions_and_metrics_consistent(tmp_path: Path):
    sf = tmp_path / "sessions.json"
    store = SessionStateStore(sf)
    store.put_session(_make_session("sc-missing", status="ACTIVE", pct=25))
    store.put_session(_make_session("sc-zero", status="ACTIVE", pct=40))
    store.put_session(_make_session("sc-drift", status="ACTIVE", pct=25))

    # K8s unreachable -> must NOT alter or drop sessions
    store.reconcile_with_k8s(None)
    assert store.last_reconcile_status == "skipped_unreachable"
    assert all(is_session_actively_mirroring(s) for s in store.sessions.values())

    # K8s reachable -> reconcile each session against actual CRD state
    live_policies = {
        "sc-zero": {"metadata": {"name": "sc-zero"}, "spec": {"sourceService": "order-service", "targetService": "shadow-service", "mirrorPercentage": 0}},
        "sc-drift": {"metadata": {"name": "sc-drift"}, "spec": {"sourceService": "order-service", "targetService": "shadow-service", "mirrorPercentage": 60}},
    }
    summary = store.reconcile_with_k8s(live_policies)
    assert summary["deactivated_missing"] == 1
    assert summary["deactivated_zero_mirror"] == 1
    assert summary["synced_from_k8s"] == 1

    # Reload from disk to prove reconciled state persisted atomically
    after_restart = SessionStateStore(sf)
    assert after_restart.sessions["sc-missing"]["status"] == "INITIALIZED"
    assert after_restart.sessions["sc-missing"]["prometheus_active"] is False
    assert after_restart.sessions["sc-zero"]["status"] == "PAUSED"
    assert after_restart.sessions["sc-zero"]["prometheus_active"] is False
    assert after_restart.sessions["sc-drift"]["status"] == "ACTIVE"
    assert after_restart.sessions["sc-drift"]["mirror_percentage"] == 60


def test_fastapi_lifespan_metrics_sd_and_unique_ids(monkeypatch):
    main.SESSIONS.clear()
    main.ANOMALIES.clear()
    monkeypatch.setenv("SHADOWCAST_API_TOKEN", "primary-token-0123456789abcdef")
    security.refresh_tokens()
    monkeypatch.setattr(
        security.k8s_bridge,
        "list_cluster_services",
        lambda: [
            {"name": "order-service", "namespace": "default", "ports": [8080]},
            {"name": "shadow-service", "namespace": "default", "ports": [8080]},
        ],
    )
    monkeypatch.setattr(main.k8s_bridge, "list_shadow_policies", lambda: {
        "sc-live": {"metadata": {"name": "sc-live"}, "spec": {"sourceService": "order-service", "targetService": "shadow-service", "mirrorPercentage": 55}},
    })
    main.state_store.put_session(_make_session("sc-live", status="ACTIVE", pct=20))
    main.state_store.put_session(_make_session("sc-gone", status="ACTIVE", pct=30))

    headers = {"Authorization": "Bearer primary-token-0123456789abcdef"}
    with TestClient(main.app) as client:
        hz = client.get("/healthz").json()
        assert hz["active_sessions"] == 1
        assert hz["state_store_ok"] is True
        assert hz["last_reconcile_status"] == "ok"

        targets = client.get("/api/v1/prometheus/targets").json()
        assert {t["labels"]["session_id"] for t in targets} == {"sc-live"}

        metrics_txt = client.get("/metrics").text
        assert 'session_id="sc-live"' in metrics_txt
        assert 'shadowcast_session_mirror_percentage{session_id="sc-live",workspace="default",primary_host="order-service.default.svc.cluster.local:8080",shadow_host="shadow-service.default.svc.cluster.local:8080"} 55' in metrics_txt
        assert 'shadowcast_session_state{session_id="sc-gone",workspace="default",primary_host="order-service.default.svc.cluster.local:8080",shadow_host="shadow-service.default.svc.cluster.local:8080"} 0' in metrics_txt
        assert 'shadowcast_session_mirror_percentage{session_id="sc-gone",workspace="default",primary_host="order-service.default.svc.cluster.local:8080",shadow_host="shadow-service.default.svc.cluster.local:8080"} 0' in metrics_txt

        # Rapid same-second session creations must not overwrite each other
        r1 = client.post("/api/v1/sessions", headers=headers, json={
            "name": "dup-name",
            "primary_url": "http://order-service.default.svc.cluster.local:8080/",
            "shadow_url": "http://shadow-service.default.svc.cluster.local:8080/",
        })
        r2 = client.post("/api/v1/sessions", headers=headers, json={
            "name": "dup-name",
            "primary_url": "http://order-service.default.svc.cluster.local:8080/",
            "shadow_url": "http://shadow-service.default.svc.cluster.local:8080/",
        })
        assert r1.status_code == 201 and r2.status_code == 201
        assert r1.json()["id"] != r2.json()["id"]


def test_multiprocess_concurrent_writes_preserve_all_sessions(tmp_path: Path):
    """Two independent OS processes writing to the same state_file must not lose updates."""
    import subprocess

    sf = tmp_path / "mp_sessions.json"
    worker_script = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from pathlib import Path; "
        "from app.state_store import SessionStateStore; "
        "sf = Path(sys.argv[2]); prefix = sys.argv[3]; count = int(sys.argv[4]); "
        "store = SessionStateStore(sf); "
        "[store.put_session({'id': f'{prefix}-{i}', 'workspace': 'default', 'name': f'{prefix}-{i}', "
        "'primary_url': 'http://order-service.default.svc.cluster.local:8080/', "
        "'shadow_url': 'http://shadow-service.default.svc.cluster.local:8080/', "
        "'mirror_percentage': i % 100, 'status': 'ACTIVE', 'circuit_breaker_active': False, "
        "'prometheus_active': True}) for i in range(count)]"
    )
    p1 = subprocess.Popen([sys.executable, "-c", worker_script, str(BACKEND_DIR), str(sf), "proc-a", "15"])
    p2 = subprocess.Popen([sys.executable, "-c", worker_script, str(BACKEND_DIR), str(sf), "proc-b", "15"])
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0

    reloaded = SessionStateStore(sf)
    assert len(reloaded.sessions) == 30
    for prefix in ("proc-a", "proc-b"):
        for i in range(15):
            assert f"{prefix}-{i}" in reloaded.sessions
    assert reloaded.revision == 30
    assert reloaded.last_corrupt_backup is None
    assert list(tmp_path.glob("*.tmp")) == []


def test_stale_temp_file_cleanup_and_same_session_concurrent_reads_writes(tmp_path: Path):
    sf = tmp_path / "sessions.json"
    store = SessionStateStore(sf)
    store.put_session(_make_session("shared-1", status="ACTIVE", pct=10))

    # Simulate interrupted writer leaving an orphaned temp file behind
    orphan = tmp_path / ".sessions.json.interrupted.tmp"
    orphan.write_text('{"partial":', encoding="utf-8")

    reloaded = SessionStateStore(sf)
    assert not orphan.exists()
    assert "shared-1" in reloaded.sessions
    assert reloaded.sessions["shared-1"]["mirror_percentage"] == 10

    # Concurrent same-session updates + concurrent reads must never corrupt JSON
    def update_pct(val: int) -> None:
        s = _make_session("shared-1", status="ACTIVE", pct=val)
        reloaded.put_session(s)

    def read_all(_: int) -> None:
        snap = reloaded.snapshot_sessions()
        assert all(isinstance(x, dict) for x in snap)

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        futs = [pool.submit(update_pct, i % 100) for i in range(20)]
        futs += [pool.submit(read_all, i) for i in range(20)]
        for f in futs:
            f.result()

    final = SessionStateStore(sf)
    assert "shared-1" in final.sessions
    assert final.last_corrupt_backup is None
