import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, HttpUrl

from .audit import emit_audit_event
from .circuit_breaker import (
    CircuitBreakerRegistry,
    build_diferencia_session_error_rate_query,
    build_diferencia_session_sample_count_query,
    build_shadow_error_rate_query,
    build_shadow_sample_count_query,
    detect_shared_shadow_clusters,
    half_open_probe_percentage,
    resolve_session_cluster_names,
)
from .config import (
    CORS_ORIGINS,
    DIFERENCIA_METRICS_PATH,
    DIFERENCIA_METRICS_TARGET,
    ENVOY_METRICS_PATH,
    ENVOY_METRICS_TARGET,
    PREFLIGHT_VERIFY_TLS,
    STATE_FILE,
)
from .k8s_bridge import k8s_bridge
from .security import refresh_tokens, validate_url_ssrf, verify_bearer_token
from .state_store import (
    SessionStateStore,
    is_session_actively_mirroring,
    is_session_scraping_metrics,
    session_state_code,
)
from .telemetry import (
    build_grafana_url,
    collect_session_metrics,
    prom_instant_sample_optional,
    prom_range_query,
)

# --- PERSISTENT SERVER-SIDE SESSION STORE (atomic + locked + restart-reconciled) ---
state_store = SessionStateStore(STATE_FILE)
SESSIONS = state_store.sessions
ANOMALIES = state_store.anomalies
circuit_breakers = CircuitBreakerRegistry()
for _s in state_store.snapshot_sessions():
    circuit_breakers.sync_from_session(_s)


def load_state() -> tuple[dict[str, dict], list[dict]]:
    res = state_store.load()
    for _sess in state_store.snapshot_sessions():
        circuit_breakers.sync_from_session(_sess)
    circuit_breakers.prune_missing(set(SESSIONS.keys()))
    return res


def save_state():
    state_store.save()


# --- 5-SECOND BACKGROUND CIRCUIT BREAKER WATCHDOG (PER-SESSION ISOLATED) ---
scheduler = AsyncIOScheduler()
_watchdog_lock = asyncio.Lock()


def _is_watchdog_candidate(session: dict) -> bool:
    status = str(session.get("status", "")).upper()
    return (
        is_session_actively_mirroring(session)
        or status == "CIRCUIT_BREAKER_HALF_OPEN"
        or (status == "CIRCUIT_BREAKER_TRIPPED" and bool(session.get("circuit_breaker_auto_recover", False)))
    )


async def circuit_breaker_watchdog():
    """Evaluate every ACTIVE, HALF_OPEN, and OPEN (auto-recover) session independently.

    Uses _watchdog_lock so overlapping runs cannot race or overwrite newer evaluations.
    Never holds state_store._lock during Prometheus or Kubernetes network calls.
    When multiple sessions share a single shadow cluster (e.g. diferencia-service):
      - Prefers session-scoped Diferencia telemetry (diferencia_candidate_responses_total).
      - If unavailable, marks attribution_status="SHARED_CLUSTER_AMBIGUOUS" and refuses to
        cross-trip unrelated sessions on unattributable cluster-level metrics.
    """
    async with _watchdog_lock:
        candidates = [s for s in state_store.snapshot_sessions() if _is_watchdog_candidate(s)]
        if not candidates:
            return

        shared_clusters = detect_shared_shadow_clusters(candidates)

        # Query Prometheus outside state_store._lock so slow scrapes never block API writes.
        # Each entry: (mode, err_sample, count_sample, attr_status, shared_with, snap_cluster)
        evaluations: dict[str, tuple[str, tuple[float, float] | None, tuple[float, float] | None, str, list[str], str]] = {}
        for snap in candidates:
            sid = snap["id"]
            _, shad_cluster = resolve_session_cluster_names(snap)
            if not shad_cluster:
                continue

            if shad_cluster in shared_clusters:
                q_dif = build_diferencia_session_error_rate_query(snap, window="10s")
                q_cnt = build_diferencia_session_sample_count_query(snap, window="10s")
                err_sample = await prom_instant_sample_optional(q_dif) if q_dif else None
                cnt_sample = await prom_instant_sample_optional(q_cnt) if (err_sample is not None and q_cnt) else None
                if err_sample is not None:
                    evaluations[sid] = (
                        "EVAL",
                        err_sample,
                        cnt_sample,
                        "SESSION_SCOPED_DIFERENCIA",
                        shared_clusters[shad_cluster],
                        shad_cluster,
                    )
                else:
                    evaluations[sid] = (
                        "AMBIGUOUS",
                        None,
                        None,
                        "SHARED_CLUSTER_AMBIGUOUS",
                        shared_clusters[shad_cluster],
                        shad_cluster,
                    )
            else:
                q = build_shadow_error_rate_query(snap, window="10s")
                q_cnt = build_shadow_sample_count_query(snap, window="10s")
                if not q:
                    continue
                err_sample = await prom_instant_sample_optional(q)
                cnt_sample = await prom_instant_sample_optional(q_cnt) if (err_sample is not None and q_cnt) else None
                evaluations[sid] = ("EVAL", err_sample, cnt_sample, "ISOLATED", [], shad_cluster)

        k8s_actions: list[tuple[str, dict, int, str]] = []
        changed_any = False
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()

        with state_store._lock:
            for sid, (mode, err_sample, cnt_sample, attr_status, shared_with, snap_cluster) in evaluations.items():
                live = SESSIONS.get(sid)
                if not live:
                    circuit_breakers.remove(sid)
                    continue
                if not _is_watchdog_candidate(live):
                    continue

                _, live_cluster = resolve_session_cluster_names(live)
                if live_cluster != snap_cluster:
                    # Session target changed while Prometheus query was in flight; discard stale sample.
                    continue

                if mode == "AMBIGUOUS":
                    prev_cb = live.get("circuit_breaker")
                    became_ambiguous, cb_dict = circuit_breakers.mark_ambiguous(live, shared_with, now_iso=now_iso)
                    live["circuit_breaker"] = cb_dict
                    if became_ambiguous:
                        emit_audit_event(
                            "circuit_breaker.attribution_ambiguous",
                            outcome="warning",
                            actor="watchdog",
                            resource=sid,
                            details={
                                "shared_cluster": snap_cluster,
                                "shared_with": cb_dict["shared_with"],
                                "reason": "no_session_scoped_diferencia_metric",
                            },
                        )
                    if prev_cb != cb_dict:
                        changed_any = True
                    continue

                err_ts = err_sample[0] if err_sample is not None else None
                err_rate = err_sample[1] if err_sample is not None else None
                sample_count = cnt_sample[1] if cnt_sample is not None else None
                prev_cb = live.get("circuit_breaker")

                transition, cb_dict = circuit_breakers.evaluate(
                    live,
                    err_rate,
                    now=now_ts,
                    attribution_status=attr_status,
                    shared_with=shared_with,
                    sample_count=sample_count,
                    sample_timestamp=err_ts,
                )
                live["circuit_breaker"] = cb_dict

                if transition == "TRIPPED":
                    live["status"] = "CIRCUIT_BREAKER_TRIPPED"
                    live["circuit_breaker_active"] = True
                    live["prometheus_active"] = False
                    live["updated_at"] = now_iso
                    rate_pct = round((err_rate or 0.0) * 100, 2)
                    ANOMALIES.append({
                        "timestamp": now_iso,
                        "session_id": sid,
                        "type": "CIRCUIT_BREAKER_TRIP",
                        "shadow_5xx_rate": rate_pct,
                        "details": f"Shadow 5xx rate ({round(rate_pct, 1)}%) exceeded threshold. Mirroring auto-zeroed.",
                    })
                    emit_audit_event(
                        "circuit_breaker.trip",
                        outcome="triggered",
                        actor="watchdog",
                        resource=sid,
                        details={
                            "shadow_5xx_rate_pct": rate_pct,
                            "threshold": cb_dict["threshold"],
                            "sample_count": cb_dict["last_sample_count"],
                            "attribution_status": attr_status,
                        },
                    )
                    k8s_actions.append((sid, dict(live), 0, "trip"))
                    changed_any = True
                elif transition == "HALF_OPEN":
                    probe_pct = half_open_probe_percentage(live)
                    live["status"] = "CIRCUIT_BREAKER_HALF_OPEN"
                    live["circuit_breaker_active"] = False
                    live["prometheus_active"] = True
                    live["updated_at"] = now_iso
                    emit_audit_event(
                        "circuit_breaker.half_open",
                        outcome="probing",
                        actor="watchdog",
                        resource=sid,
                        details={"probe_percentage": probe_pct, "attribution_status": attr_status},
                    )
                    k8s_actions.append((sid, dict(live), probe_pct, "half_open"))
                    changed_any = True
                elif transition == "RECOVERED":
                    restore_pct = int(live.get("mirror_percentage", 0) or 0)
                    live["status"] = "ACTIVE"
                    live["circuit_breaker_active"] = False
                    live["prometheus_active"] = True
                    live["updated_at"] = now_iso
                    emit_audit_event(
                        "circuit_breaker.recover",
                        outcome="recovered",
                        actor="watchdog",
                        resource=sid,
                        details={
                            "shadow_5xx_rate_pct": round((err_rate or 0.0) * 100, 2),
                            "mirror_percentage": restore_pct,
                            "attribution_status": attr_status,
                        },
                    )
                    k8s_actions.append((sid, dict(live), restore_pct, "recover"))
                    changed_any = True
                elif prev_cb != cb_dict:
                    changed_any = True

            if changed_any:
                save_state()

        # Execute Kubernetes API updates strictly OUTSIDE state_store._lock so a stalled
        # API server never blocks reads/writes or aborts other sessions' updates.
        k8s_updates: dict[str, dict] = {}
        for sid, snap, target_pct, action in k8s_actions:
            try:
                res = k8s_bridge.upsert_shadow_policy(snap, target_pct)
                k8s_updates[sid] = res if isinstance(res, dict) else {"synced": True}
            except Exception as exc:
                k8s_updates[sid] = {"synced": False, "error": str(exc), "pending_action": action}
                emit_audit_event(
                    "circuit_breaker.k8s_sync_failed",
                    outcome="error",
                    actor="watchdog",
                    resource=sid,
                    details={"action": action, "target_percentage": target_pct, "error": str(exc)},
                )

        if k8s_updates:
            with state_store._lock:
                updated_sync = False
                for sid, res in k8s_updates.items():
                    live = SESSIONS.get(sid)
                    if live is not None:
                        live["k8s_sync"] = res
                        updated_sync = True
                if updated_sync:
                    save_state()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Fail closed on missing/weak/default production credentials before serving traffic.
    tokens = refresh_tokens()
    reconcile_summary = state_store.reconcile_with_k8s(k8s_bridge.list_shadow_policies())
    for _sess in state_store.snapshot_sessions():
        circuit_breakers.sync_from_session(_sess)
    circuit_breakers.prune_missing(set(SESSIONS.keys()))
    emit_audit_event(
        "config.startup_validation",
        outcome="success",
        actor="system",
        details={
            "token_count": len(tokens),
            "preflight_verify_tls": PREFLIGHT_VERIFY_TLS,
            "restart_reconcile": reconcile_summary,
        },
    )
    if not scheduler.running:
        scheduler.add_job(
            circuit_breaker_watchdog,
            "interval",
            seconds=5,
            id="circuit-breaker-watchdog",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
    try:
        yield
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)


app = FastAPI(title="ShadowCast Control Plane", version="1.1.0-PROD", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


# --- REQUEST MODELS ---
class PreflightRequest(BaseModel):
    primary_url: HttpUrl
    shadow_url: HttpUrl


class SessionCreateRequest(BaseModel):
    workspace: str = "default"
    name: str
    primary_url: HttpUrl
    shadow_url: HttpUrl
    mirror_percentage: int = Field(default=25, ge=0, le=100)
    inject_shadow_header: bool = True
    strip_auth_headers: bool = True
    circuit_breaker_threshold: float = Field(default=0.20, ge=0.01, le=1.0)
    circuit_breaker_recovery_threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    circuit_breaker_min_samples: int = Field(default=5, ge=1, le=10000)
    circuit_breaker_recovery_successes_required: int = Field(default=2, ge=1, le=20)
    circuit_breaker_max_metric_age_seconds: float = Field(default=30.0, ge=5.0, le=300.0)
    circuit_breaker_cooldown_seconds: float = Field(default=30.0, ge=0.0, le=3600.0)
    circuit_breaker_auto_recover: bool = False


class SessionUpdatePercentRequest(BaseModel):
    mirror_percentage: int = Field(ge=0, le=100)


# --- PUBLIC INFRASTRUCTURE ENDPOINTS (restrict via NetworkPolicy/private bind) ---
@app.get("/healthz")
async def healthz():
    sessions = state_store.snapshot_sessions()
    return {
        "status": "ok",
        "k8s_connected": k8s_bridge.connected,
        "active_sessions": sum(1 for s in sessions if is_session_actively_mirroring(s)),
        **state_store.health_metadata(),
    }


def _prom_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _session_state_code(session: dict) -> int:
    return session_state_code(session)


@app.get("/metrics", response_class=PlainTextResponse)
async def control_plane_metrics():
    """Expose session lifecycle, mirror percentage, and circuit-breaker gauges for Prometheus."""
    lines = [
        "# HELP shadowcast_session_state Session state (0=INITIALIZED, 1=ACTIVE, 2=PAUSED, 3=CIRCUIT_BREAKER_TRIPPED, 4=CIRCUIT_BREAKER_HALF_OPEN)",
        "# TYPE shadowcast_session_state gauge",
        "# HELP shadowcast_session_mirror_percentage Effective active mirror percentage (0 when paused or tripped)",
        "# TYPE shadowcast_session_mirror_percentage gauge",
        "# HELP shadowcast_session_configured_mirror_percentage User-configured mirror percentage",
        "# TYPE shadowcast_session_configured_mirror_percentage gauge",
        "# HELP shadowcast_session_circuit_breaker_tripped 1 if circuit breaker is tripped (OPEN) for this session",
        "# TYPE shadowcast_session_circuit_breaker_tripped gauge",
        "# HELP shadowcast_session_circuit_breaker_threshold Configured 5xx error ratio threshold",
        "# TYPE shadowcast_session_circuit_breaker_threshold gauge",
    ]
    for s in state_store.snapshot_sessions():
        pri_host = urlparse(s["primary_url"]).netloc
        shad_host = urlparse(s["shadow_url"]).netloc
        labels = (
            f'session_id="{_prom_escape(str(s["id"]))}",'
            f'workspace="{_prom_escape(str(s.get("workspace", "default")))}",'
            f'primary_host="{_prom_escape(pri_host)}",'
            f'shadow_host="{_prom_escape(shad_host)}"'
        )
        state_code = _session_state_code(s)
        configured_pct = int(s.get("mirror_percentage", 0) or 0)
        if state_code == 1:
            effective_pct = configured_pct
        elif state_code == 4:
            effective_pct = half_open_probe_percentage(s)
        else:
            effective_pct = 0
        tripped = 1 if state_code == 3 else 0
        threshold = float(s.get("circuit_breaker_threshold", 0.20))

        lines.append(f"shadowcast_session_state{{{labels}}} {state_code}")
        lines.append(f"shadowcast_session_mirror_percentage{{{labels}}} {effective_pct}")
        lines.append(f"shadowcast_session_configured_mirror_percentage{{{labels}}} {configured_pct}")
        lines.append(f"shadowcast_session_circuit_breaker_tripped{{{labels}}} {tripped}")
        lines.append(f"shadowcast_session_circuit_breaker_threshold{{{labels}}} {threshold}")

    return PlainTextResponse(
        "\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.get("/api/v1/prometheus/targets")
async def prometheus_http_sd():
    """Auto-activates Prometheus scraping for all ACTIVE sessions via http_sd_configs.

    Emits separate target groups for Envoy (/stats/prometheus) and Diferencia (/metrics)
    so Prometheus scrapes the correct metrics path for each exporter without credentials.
    Uses canonical is_session_actively_mirroring() so HTTP SD and /metrics never diverge.
    """
    targets = []
    for s in state_store.snapshot_sessions():
        if is_session_scraping_metrics(s):
            common_labels = {
                "job": "shadowcast-active-sessions",
                "session_id": s["id"],
                "workspace": s.get("workspace", "default"),
                "primary_host": urlparse(s["primary_url"]).netloc,
                "shadow_host": urlparse(s["shadow_url"]).netloc,
            }
            targets.append({
                "targets": [ENVOY_METRICS_TARGET],
                "labels": {
                    **common_labels,
                    "component": "envoy",
                    "__metrics_path__": ENVOY_METRICS_PATH,
                },
            })
            targets.append({
                "targets": [DIFERENCIA_METRICS_TARGET],
                "labels": {
                    **common_labels,
                    "component": "diferencia",
                    "__metrics_path__": DIFERENCIA_METRICS_PATH,
                },
            })
    return targets


# --- AUTHENTICATED CLI & GTK DESKTOP ENDPOINTS ---
@app.get("/api/v1/auth/verify", dependencies=[Depends(verify_bearer_token)])
async def verify_client_auth():
    return {
        "authenticated": True,
        "k8s_connected": k8s_bridge.connected,
        "total_sessions": len(SESSIONS),
    }


@app.get("/api/v1/cluster/services", dependencies=[Depends(verify_bearer_token)])
async def get_cluster_services():
    return k8s_bridge.list_cluster_services()


@app.post("/api/v1/validation/preflight", dependencies=[Depends(verify_bearer_token)])
async def preflight_validation(req: PreflightRequest):
    pri_str, shad_str = str(req.primary_url), str(req.shadow_url)
    pri_ip = validate_url_ssrf(pri_str)
    shad_ip = validate_url_ssrf(shad_str)

    async def probe(url: str, ip: str) -> dict:
        t0 = time.perf_counter()
        if ip.startswith("k8s-service:"):
            svc_name = ip.split(":", 1)[1]
            known = {s["name"]: s for s in k8s_bridge.list_cluster_services()}
            if svc_name in known:
                return {
                    "reachable": True,
                    "status_code": 200,
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "resolved_ip": f"cluster-svc ({svc_name})",
                }
        try:
            # Strict TLS verification by default; redirects disabled to prevent SSRF bypasses.
            async with httpx.AsyncClient(timeout=4.0, verify=PREFLIGHT_VERIFY_TLS, follow_redirects=False) as hc:
                r = await hc.get(url)
                return {
                    "reachable": True,
                    "status_code": r.status_code,
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "resolved_ip": ip,
                }
        except Exception as exc:
            return {
                "reachable": False,
                "status_code": 0,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                "resolved_ip": ip,
                "error": str(exc),
            }

    pri_check = await probe(pri_str, pri_ip)
    shad_check = await probe(shad_str, shad_ip)
    return {
        "valid": pri_check["reachable"] and shad_check["reachable"],
        "primary_check": pri_check,
        "shadow_check": shad_check,
    }


@app.post("/api/v1/sessions", status_code=201, dependencies=[Depends(verify_bearer_token)])
async def create_session(req: SessionCreateRequest):
    validate_url_ssrf(str(req.primary_url))
    validate_url_ssrf(str(req.shadow_url))

    slug = "".join(c if c.isalnum() else "-" for c in req.name.lower()).strip("-") or "session"
    with state_store._lock:
        session_id = f"sc-{slug}-{int(time.time())}"
        if session_id in SESSIONS:
            session_id = f"{session_id}-{uuid.uuid4().hex[:6]}"
        session = {
            "id": session_id,
            "workspace": req.workspace,
            "name": req.name,
            "primary_url": str(req.primary_url),
            "shadow_url": str(req.shadow_url),
            "mirror_percentage": req.mirror_percentage,
            "inject_shadow_header": req.inject_shadow_header,
            "strip_auth_headers": req.strip_auth_headers,
            "circuit_breaker_threshold": req.circuit_breaker_threshold,
            "circuit_breaker_recovery_threshold": (
                req.circuit_breaker_recovery_threshold
                if req.circuit_breaker_recovery_threshold is not None
                else round(min(req.circuit_breaker_threshold, req.circuit_breaker_threshold * 0.5), 4)
            ),
            "circuit_breaker_min_samples": req.circuit_breaker_min_samples,
            "circuit_breaker_recovery_successes_required": req.circuit_breaker_recovery_successes_required,
            "circuit_breaker_max_metric_age_seconds": req.circuit_breaker_max_metric_age_seconds,
            "circuit_breaker_cooldown_seconds": req.circuit_breaker_cooldown_seconds,
            "circuit_breaker_auto_recover": req.circuit_breaker_auto_recover,
            "circuit_breaker_active": False,
            "status": "INITIALIZED",
            "prometheus_active": False,
            "grafana_url": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        saved = state_store.put_session(session)
        circuit_breakers.sync_from_session(saved)
    emit_audit_event(
        "session.create",
        resource=session_id,
        details={"workspace": req.workspace, "mirror_percentage": req.mirror_percentage},
    )
    return saved


@app.get("/api/v1/sessions", dependencies=[Depends(verify_bearer_token)])
async def list_sessions():
    result = []
    for session in state_store.snapshot_sessions():
        if session.get("grafana_url"):
            session["grafana_url"] = build_grafana_url(session)
        result.append(session)
    return result


@app.get("/api/v1/sessions/{session_id}", dependencies=[Depends(verify_bearer_token)])
async def get_session(session_id: str):
    session = state_store.get_session_copy(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.get("grafana_url"):
        session["grafana_url"] = build_grafana_url(session)
    return session


@app.post("/api/v1/sessions/{session_id}/apply", dependencies=[Depends(verify_bearer_token)])
async def apply_session(session_id: str):
    snap = state_store.get_session_copy(session_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Session not found")

    k8s_result = k8s_bridge.upsert_shadow_policy(snap, snap["mirror_percentage"])
    with state_store._lock:
        session = SESSIONS.get(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        session["status"] = "ACTIVE"
        session["circuit_breaker_active"] = False
        session["circuit_breaker"] = circuit_breakers.reset(session)
        session["prometheus_active"] = True
        session["grafana_url"] = build_grafana_url(session)
        session["k8s_sync"] = k8s_result
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        saved = state_store.put_session(session)
    emit_audit_event(
        "session.apply",
        resource=session_id,
        details={"mirror_percentage": saved["mirror_percentage"], "k8s_synced": k8s_result.get("synced", False)},
    )
    return saved


@app.post("/api/v1/sessions/{session_id}/pause", dependencies=[Depends(verify_bearer_token)])
async def pause_session(session_id: str):
    snap = state_store.get_session_copy(session_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Session not found")

    k8s_result = k8s_bridge.upsert_shadow_policy(snap, 0)
    with state_store._lock:
        session = SESSIONS.get(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        session["status"] = "PAUSED"
        session["circuit_breaker_active"] = False
        session["circuit_breaker"] = circuit_breakers.reset(session)
        session["prometheus_active"] = False
        session["k8s_sync"] = k8s_result if isinstance(k8s_result, dict) else {"synced": True}
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        saved = state_store.put_session(session)
    emit_audit_event("session.pause", resource=session_id)
    return saved


@app.post("/api/v1/sessions/{session_id}/circuit-breaker/reset", dependencies=[Depends(verify_bearer_token)])
async def reset_circuit_breaker(session_id: str):
    """Manually reset a tripped or half-open circuit breaker and restore mirroring."""
    snap = state_store.get_session_copy(session_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Session not found")

    restore_pct = int(snap.get("mirror_percentage", 0) or 0)
    k8s_result = k8s_bridge.upsert_shadow_policy(snap, restore_pct)
    with state_store._lock:
        session = SESSIONS.get(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        session["status"] = "ACTIVE"
        session["circuit_breaker_active"] = False
        session["circuit_breaker"] = circuit_breakers.reset(session)
        session["prometheus_active"] = True
        session["k8s_sync"] = k8s_result if isinstance(k8s_result, dict) else {"synced": True}
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        saved = state_store.put_session(session)
    emit_audit_event(
        "circuit_breaker.manual_reset",
        outcome="recovered",
        actor="operator",
        resource=session_id,
        details={"mirror_percentage": restore_pct},
    )
    return saved


@app.patch("/api/v1/sessions/{session_id}/percentage", dependencies=[Depends(verify_bearer_token)])
async def update_mirror_percentage(session_id: str, req: SessionUpdatePercentRequest):
    sync_snap: dict | None = None
    sync_pct = 0
    with state_store._lock:
        session = SESSIONS.get(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")

        prev = session.get("mirror_percentage")
        session["mirror_percentage"] = req.mirror_percentage
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        saved = state_store.put_session(session)
        if is_session_actively_mirroring(session):
            sync_snap = dict(saved)
            sync_pct = req.mirror_percentage
        elif str(session.get("status", "")).upper() == "CIRCUIT_BREAKER_HALF_OPEN":
            sync_snap = dict(saved)
            sync_pct = half_open_probe_percentage(saved)

    if sync_snap is not None:
        k8s_bridge.upsert_shadow_policy(sync_snap, sync_pct)

    emit_audit_event(
        "session.update_percentage",
        resource=session_id,
        details={"previous_percentage": prev, "mirror_percentage": req.mirror_percentage},
    )
    return saved


@app.delete("/api/v1/sessions/{session_id}", dependencies=[Depends(verify_bearer_token)])
async def delete_session(session_id: str):
    with state_store._lock:
        if session_id not in SESSIONS:
            raise HTTPException(status_code=404, detail="Session not found")
        circuit_breakers.remove(session_id)
        state_store.delete_session(session_id)
    k8s_bridge.delete_shadow_policy(session_id)
    emit_audit_event("session.delete", resource=session_id)
    return {"deleted": True, "session_id": session_id}


@app.get("/api/v1/sessions/{session_id}/metrics", dependencies=[Depends(verify_bearer_token)])
async def get_session_metrics(session_id: str, window: int = 300):
    session = state_store.get_session_copy(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return await collect_session_metrics(session, window_sec=window)


@app.get("/api/v1/sessions/{session_id}/timeseries", dependencies=[Depends(verify_bearer_token)])
async def get_session_timeseries(session_id: str, minutes: int = 15):
    session = state_store.get_session_copy(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    pri_cluster, shad_cluster = resolve_session_cluster_names(session)
    pri_sel = f'envoy_cluster_name="{pri_cluster}"' if pri_cluster else 'envoy_cluster_name!~".*(shadow|diferencia).*"'
    shad_sel = f'envoy_cluster_name="{shad_cluster}"' if shad_cluster else 'envoy_cluster_name=~".*(shadow|diferencia).*"'
    pri_series = await prom_range_query(f'sum(rate(envoy_cluster_upstream_rq_total{{{pri_sel}}}[1m]))', minutes)
    shad_series = await prom_range_query(f'sum(rate(envoy_cluster_upstream_rq_total{{{shad_sel}}}[1m]))', minutes)
    return {"session_id": session_id, "primary_rps": pri_series, "shadow_rps": shad_series}


@app.get("/api/v1/anomalies", dependencies=[Depends(verify_bearer_token)])
async def list_anomalies(session_id: Optional[str] = None):
    return state_store.snapshot_anomalies(session_id=session_id, limit=100)
