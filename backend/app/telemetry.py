from urllib.parse import urlencode, urlparse
import httpx
from .circuit_breaker import resolve_session_cluster_names
from .config import (
    PROMETHEUS_URL,
    GRAFANA_URL,
    GRAFANA_DASHBOARD_UID,
    GRAFANA_ORG_ID,
    ENVOY_SHADOW_CLUSTER,
)

async def prom_instant_sample_optional(query: str) -> tuple[float, float] | None:
    """Query Prometheus and return (sample_timestamp, value), or None if missing/invalid/failed.

    Callers that must detect stale metrics or distinguish missing telemetry from a real 0.0
    error rate should use this helper.
    """
    import math

    try:
        async with httpx.AsyncClient(timeout=3.0) as hc:
            resp = await hc.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": query})
            if resp.status_code != 200:
                return None
            data = resp.json()
            if data.get("status") != "success":
                return None
            results = data.get("data", {}).get("result", [])
            if not results:
                return None
            pair = results[0].get("value", [])
            if len(pair) != 2:
                return None
            ts = float(pair[0])
            val = float(pair[1])
            if math.isnan(ts) or math.isinf(ts) or math.isnan(val) or math.isinf(val):
                return None
            return (ts, round(val, 4))
    except Exception:
        return None


async def prom_instant_query_optional(query: str) -> float | None:
    """Query Prometheus and return None when no series exists or the query fails."""
    sample = await prom_instant_sample_optional(query)
    return None if sample is None else sample[1]


async def prom_instant_query(query: str) -> float:
    val = await prom_instant_query_optional(query)
    return 0.0 if val is None else val

async def prom_range_query(query: str, minutes: int = 15, step: str = "15s") -> list[dict]:
    import time
    end = int(time.time())
    start = end - (minutes * 60)
    try:
        async with httpx.AsyncClient(timeout=4.0) as hc:
            resp = await hc.get(
                f"{PROMETHEUS_URL}/api/v1/query_range",
                params={"query": query, "start": start, "end": end, "step": step},
            )
            data = resp.json()
            results = data.get("data", {}).get("result", [])
            if not results:
                return []
            return [{"ts": int(pt[0]), "value": round(float(pt[1]), 4)} for pt in results[0].get("values", [])]
    except Exception:
        return []

def _resolve_envoy_clusters(session: dict) -> tuple[str, str]:
    """Map session URLs to the short cluster names exported by Envoy."""
    pri_hostname = (urlparse(session["primary_url"]).hostname or "").lower()
    shad_hostname = (urlparse(session["shadow_url"]).hostname or "").lower()

    if pri_hostname.endswith(".svc.cluster.local") or pri_hostname.endswith(".svc"):
        pri_cluster = pri_hostname.split(".")[0]
    else:
        pri_cluster = pri_hostname

    if shad_hostname.endswith(".svc.cluster.local") or shad_hostname.endswith(".svc"):
        shad_cluster = ENVOY_SHADOW_CLUSTER
    else:
        shad_cluster = shad_hostname

    return pri_cluster, shad_cluster


def build_grafana_url(session: dict) -> str:
    """Build a properly URL-encoded Grafana deep link for the shadowcast-live dashboard."""
    pri_host, shad_host = _resolve_envoy_clusters(session)
    params = urlencode(
        {
            "orgId": GRAFANA_ORG_ID,
            "var-session_id": session["id"],
            "var-primary_host": pri_host,
            "var-shadow_host": shad_host,
            "from": "now-15m",
            "to": "now",
            "refresh": "5s",
        }
    )
    base = GRAFANA_URL.rstrip("/")
    return f"{base}/d/{GRAFANA_DASHBOARD_UID}/shadowcast-live-traffic-observability?{params}"

async def collect_session_metrics(session: dict, window_sec: int = 300) -> dict:
    w = f"{window_sec}s"
    pri_cluster, shad_cluster = resolve_session_cluster_names(session)
    # Scope queries strictly to THIS session's own primary/shadow Envoy clusters
    # so concurrent sessions never collapse onto a shared default shadow cluster.
    pri_selector = f'envoy_cluster_name="{pri_cluster}"' if pri_cluster else 'envoy_cluster_name!~".*(shadow|diferencia).*"'
    shad_selector = f'envoy_cluster_name="{shad_cluster}"' if shad_cluster else 'envoy_cluster_name=~".*(shadow|diferencia).*"'

    pri_rps = await prom_instant_query(f'sum(rate(envoy_cluster_upstream_rq_total{{{pri_selector}}}[{w}]))')
    shad_rps = await prom_instant_query(f'sum(rate(envoy_cluster_upstream_rq_total{{{shad_selector}}}[{w}]))')

    pri_2xx = await prom_instant_query(f'sum(rate(envoy_cluster_upstream_rq_xx{{{pri_selector},envoy_response_code_class="2"}}[{w}]))')
    shad_2xx = await prom_instant_query(f'sum(rate(envoy_cluster_upstream_rq_xx{{{shad_selector},envoy_response_code_class="2"}}[{w}]))')
    shad_5xx = await prom_instant_query(f'sum(rate(envoy_cluster_upstream_rq_xx{{{shad_selector},envoy_response_code_class="5"}}[{w}]))')

    pri_pass = round((pri_2xx / pri_rps) * 100, 2) if pri_rps > 0 else 100.0
    shad_pass = round((shad_2xx / shad_rps) * 100, 2) if shad_rps > 0 else 100.0
    shad_err_rate = round((shad_5xx / shad_rps), 4) if shad_rps > 0 else 0.0

    pri_p50 = await prom_instant_query(f'histogram_quantile(0.50, sum(rate(envoy_cluster_upstream_rq_time_bucket{{{pri_selector}}}[{w}])) by (le))')
    pri_p95 = await prom_instant_query(f'histogram_quantile(0.95, sum(rate(envoy_cluster_upstream_rq_time_bucket{{{pri_selector}}}[{w}])) by (le))')
    pri_p99 = await prom_instant_query(f'histogram_quantile(0.99, sum(rate(envoy_cluster_upstream_rq_time_bucket{{{pri_selector}}}[{w}])) by (le))')

    shad_p50 = await prom_instant_query(f'histogram_quantile(0.50, sum(rate(envoy_cluster_upstream_rq_time_bucket{{{shad_selector}}}[{w}])) by (le))')
    shad_p95 = await prom_instant_query(f'histogram_quantile(0.95, sum(rate(envoy_cluster_upstream_rq_time_bucket{{{shad_selector}}}[{w}])) by (le))')
    shad_p99 = await prom_instant_query(f'histogram_quantile(0.99, sum(rate(envoy_cluster_upstream_rq_time_bucket{{{shad_selector}}}[{w}])) by (le))')

    mismatches = await prom_instant_query(f'sum(rate(diferencia_mismatches_total[{w}]))')

    # Server-side Apdex calculation (T=250ms, F=1000ms)
    apdex_penalty = 0.0 if shad_p95 <= 250 else (0.15 if shad_p95 <= 1000 else 0.45)
    shad_apdex = round(max(0.0, min(1.0, (shad_pass / 100.0) - apdex_penalty)), 2)
    pri_apdex = round(max(0.0, min(1.0, (pri_pass / 100.0) - (0.0 if pri_p95 <= 250 else 0.15))), 2)

    return {
        "session_id": session["id"],
        "window_seconds": window_sec,
        "primary": {
            "rps": round(pri_rps, 2),
            "success_rate_2xx": pri_pass,
            "latency_p50_ms": round(pri_p50, 2),
            "latency_p95_ms": round(pri_p95, 2),
            "latency_p99_ms": round(pri_p99, 2),
            "apdex_score": pri_apdex,
        },
        "shadow": {
            "rps": round(shad_rps, 2),
            "success_rate_2xx": shad_pass,
            "error_rate_5xx": shad_err_rate,
            "latency_p50_ms": round(shad_p50, 2),
            "latency_p95_ms": round(shad_p95, 2),
            "latency_p99_ms": round(shad_p99, 2),
            "apdex_score": shad_apdex,
            "diferencia_mismatch_rps": round(mismatches, 3),
        },
        "delta": {
            "p95_latency_ms": round(shad_p95 - pri_p95, 2),
            "success_rate_drop": round(pri_pass - shad_pass, 2),
            "circuit_breaker_status": (
                "TRIPPED"
                if session.get("circuit_breaker_active")
                else (
                    "HALF_OPEN"
                    if (session.get("circuit_breaker") or {}).get("state") == "HALF_OPEN"
                    else "NORMAL"
                )
            ),
            "circuit_breaker_state": (session.get("circuit_breaker") or {}).get(
                "state",
                "OPEN" if session.get("circuit_breaker_active") else "CLOSED",
            ),
            "attribution_status": (session.get("circuit_breaker") or {}).get("attribution_status", "ISOLATED"),
        },
    }
