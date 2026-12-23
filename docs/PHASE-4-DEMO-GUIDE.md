# ShadowCast Phase 4 — End-to-End Integration & LinkedIn Demo Guide

Complete guide for auto-provisioned Grafana observability, Prometheus HTTP Service Discovery, controlled traffic generation, reversible circuit-breaker demonstration, and a tight **45–60 second LinkedIn recording sequence**.

---

## Architecture Overview

Editable diagram source: [docs/architecture.mmd](architecture.mmd) (renders natively on GitHub, Notion, and Mermaid Live Editor).

```text
  ShadowCast CLI  /  GTK4 Libadwaita Cockpit  (shared ~/.config/shadowcast/config.toml)
                           │  Bearer Token Auth
                           ▼
             FastAPI Control Plane (:8000)
        ┌──────────────────┼──────────────────────┐
        │                  │                      │
  ShadowPolicy CRD   GET /api/v1/prometheus/    5s Circuit Breaker
  (upsert / 0%)      targets (HTTP SD)          Watchdog (APScheduler)
        │                  │                      ▲
        ▼                  │ (5s refresh)         │ PromQL 5xx ratio
  Go K8s Operator          ▼                      │
  (Envoy xDS :18000)  Prometheus (:9090) ◄────────┤
        │                  ▲                      │
        ▼                  │ /stats/prometheus    │ /metrics
  Envoy Proxy (:10001) ────┤ :9901                │ :8060
     │            │        │                      │
     ▼ (100%)     ▼ (async)▼                      │
  order-service  shadow-service  Diferencia ──────┘
   (:8080)        (:8080)         (:8080/:8060)
                           │
                           ▼
               Grafana (:3000) — uid: shadowcast-live
        Auto-provisioned via Helm (.Files.Get) with deep links
```

---

## Environment Variables Reference

### FastAPI Control Plane (`backend/app/config.py`)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SHADOWCAST_API_TOKEN` | `sc-dev-token-change-in-prod` | Bearer token required by CLI & GTK4 (always override in prod) |
| `SHADOWCAST_DATA_DIR` | `backend/data` | Persistent directory for `sessions.json` |
| `SHADOWCAST_NAMESPACE` | `default` | Target Kubernetes namespace for `ShadowPolicy` CRDs |
| `PROMETHEUS_URL` | `http://localhost:9090` | Prometheus base URL queried by telemetry & circuit breaker |
| `GRAFANA_URL` | `http://localhost:3000` | Public/port-forwarded Grafana base URL for deep links |
| `GRAFANA_DASHBOARD_UID` | `shadowcast-live` | Dashboard UID matching `grafana-dashboard.json` |
| `GRAFANA_ORG_ID` | `1` | Grafana organization ID query parameter (`orgId`) |
| `ENVOY_METRICS_TARGET` | `envoy-service.default.svc.cluster.local:9901` | Envoy admin/metrics target emitted via HTTP SD |
| `ENVOY_METRICS_PATH` | `/stats/prometheus` | Prometheus scrape path for Envoy |
| `DIFERENCIA_METRICS_TARGET` | `diferencia.default.svc.cluster.local:8060` | Diferencia metrics target emitted via HTTP SD |
| `DIFERENCIA_METRICS_PATH` | `/metrics` | Prometheus scrape path for Diferencia |

### CLI & GTK4 Desktop (`~/.config/shadowcast/config.toml`)

| Variable / Key | Default | Purpose |
| :--- | :--- | :--- |
| `SHADOWCAST_CONFIG_DIR` | `~/.config/shadowcast` | Optional override for shared config directory |
| `server_url` | `http://localhost:8000` | FastAPI control-plane base URL |
| `api_token` | `""` | Bearer token (stored with `0600` permissions) |
| `default_workspace` | `default` | Default workspace name for new sessions |

---

## Verified Ports & Services

| Component | Service Name | Port(s) | Metrics Path |
| :--- | :--- | :--- | :--- |
| FastAPI Backend | `shadowcast-backend` (override via `values.yaml`) | `8000` | `/metrics` |
| Prometheus | `prometheus-service` | `9090` | `/metrics` |
| Grafana | `grafana` (cluster stack) | `3000` | — |
| Envoy Proxy | `envoy-service` | `10001` (ingress), `9901` (admin/metrics) | `/stats/prometheus` |
| Diferencia | `diferencia` | `8080` (proxy), `8060` (metrics) | `/metrics` |
| Primary App | `order-service` | `8080` | — |
| Shadow App | `shadow-service` | `8080` | — |

---

## Deployment & Validation Commands

```bash
# 1. Validate Helm chart and rendered templates
helm lint charts/shadowcast
helm template shadowcast charts/shadowcast \
  --set backend.httpSdUrl="http://shadowcast-backend.default.svc.cluster.local:8000/api/v1/prometheus/targets" \
  --set backend.metricsTarget="shadowcast-backend.default.svc.cluster.local:8000" \
  --set prometheus.controllerTarget=""

# 2. Deploy sample Primary/Shadow apps and ShadowCast chart
kubectl apply -f config/samples/test-services.yaml
helm upgrade --install shadowcast charts/shadowcast -n default \
  --set prometheus.controllerTarget=""

# 3. Verify pods and services
kubectl get pods,svc -n default

# 4. Port-forward for local CLI / GTK4 demo (keep internal services ClusterIP!)
kubectl port-forward svc/envoy-service 10001:10001 -n default &
kubectl port-forward svc/prometheus-service 9090:9090 -n default &
kubectl port-forward svc/grafana 3000:3000 -n monitoring &

# 5. Start FastAPI control plane (use a strong token in real environments)
export SHADOWCAST_API_TOKEN="<your-token>"
export PROMETHEUS_URL="http://localhost:9090"
export GRAFANA_URL="http://localhost:3000"
backend/.venv/bin/uvicorn app.main:app --app-dir backend --host 0.0.0.0 --port 8000
```

---

## 45–60 Second LinkedIn Demo Sequence

### Pre-recording Setup
- Left half of screen: Terminal (`shadowcast` CLI + `scripts/generate-demo-traffic.sh`).
- Right half of screen: **ShadowCast Cockpit** (`desktop-gtk/.venv/bin/shadowcast-gtk`).
- Browser tab ready for Grafana (`http://localhost:3000`).

### 0–10s — Introduce ShadowCast Cockpit & Architecture
- Show **ShadowCast Cockpit** (`CONNECTED` badge, dark GNOME/Libadwaita UI) alongside the architecture diagram.
- Voiceover/caption: *"Zero-risk Kubernetes traffic shadowing with Envoy xDS, Go operator, FastAPI control plane, Prometheus HTTP SD, and native GTK4 desktop cockpit."*

### 10–20s — Create & Apply a Shadow Session
```bash
shadowcast session create \
  --name checkout-v2 \
  --primary http://order-service.default.svc.cluster.local:8080 \
  --shadow http://shadow-service.default.svc.cluster.local:8080 \
  --percent 50 \
  --apply
```
- Show the new session instantly appearing as `ACTIVE (50%)` in the GTK4 **Sessions & Control** page.

### 20–30s — Auto-Discovery in Prometheus (5s refresh)
```bash
curl -s http://localhost:8000/api/v1/prometheus/targets | jq .
```
- Point out the two target groups automatically emitted with `session_id`, `primary_host`, `shadow_host`, Envoy `:9901/stats/prometheus`, and Diferencia `:8060/metrics`.

### 30–40s — Open Pre-Filtered Grafana Dashboard
```bash
shadowcast grafana <session-id>
```
*(Or click **Open Grafana ↗** in the GTK4 Cockpit.)*
- Confirm Grafana opens `shadowcast-live` with `var-session_id`, `var-primary_host`, and `var-shadow_host` pre-selected and 5s refresh enabled.

### 40–50s — Generate Live Traffic & Show Panels
```bash
./scripts/generate-demo-traffic.sh --url http://127.0.0.1:10001/ --rps 6 --duration 60
```
- Highlight **Primary vs Shadow RPS**, **2xx Success Rate**, **P50/P95/P99 Latency**, **Diferencia Mismatches**, and **Active Mirror % (50%)** updating live in both Grafana and the GTK4 **Live Telemetry** page.

### 50–60s — Controlled Circuit Breaker Protection
- Show the watchdog tripping at the **default 20% Shadow 5xx threshold** (without modifying Primary or lowering the threshold!).
- Show `CIRCUIT_BREAKER_TRIPPED`, effective mirror dropping to **0%**, and the red alert banner in both GTK4 and Grafana.

---

## Safe, Reversible Circuit Breaker Demonstration

The watchdog in `backend/app/main.py` runs every **5 seconds** and queries:

```promql
sum(rate(envoy_cluster_upstream_rq_xx{envoy_cluster_name=~".*shadow.*",envoy_response_code_class="5"}[10s]))
/ clamp_min(sum(rate(envoy_cluster_upstream_rq_total{envoy_cluster_name=~".*shadow.*"}[10s])), 0.001)
```

If that ratio exceeds `circuit_breaker_threshold` (default `0.20` = **20%**), it sets `ShadowPolicy.spec.mirrorPercentage` to `0`, marks the session `CIRCUIT_BREAKER_TRIPPED`, stops exposing active-session HTTP SD targets, and appends a `CIRCUIT_BREAKER_TRIP` anomaly.

**`order-service` (Primary) is NEVER modified.**

### 1. Inject Temporary 500s on `shadow-service` Only
```bash
# Save current image/args first (config/samples/test-services.yaml uses hashicorp/http-echo:latest)
kubectl set image deployment/shadow-service app=python:3.12-slim -n default
kubectl patch deployment/shadow-service -n default --type='json' -p='[
  {"op":"replace","path":"/spec/template/spec/containers/0/command","value":["python3","-c"]},
  {"op":"replace","path":"/spec/template/spec/containers/0/args","value":["from http.server import BaseHTTPRequestHandler, HTTPServer\nclass H(BaseHTTPRequestHandler):\n  def do_GET(self):\n    self.send_response(500); self.end_headers(); self.wfile.write(b\"SHADOW_500_FAULT\")\n  def log_message(self,*a): pass\nHTTPServer((\"0.0.0.0\",8080),H).serve_forever()"]}
]'
kubectl rollout status deployment/shadow-service -n default
```

### 2. Keep Traffic Running & Observe Trip (within ~5–15 seconds)
- Watch `shadowcast session list` → status transitions to `CIRCUIT_BREAKER_TRIPPED`.
- Watch `shadowcast metrics <session-id>` → `TRIPPED`.
- Watch Grafana **Shadow 5xx Error Rate** cross the dashed 20% threshold, **Active Mirror %** drop to `0%`, and **Circuit Breaker Status** turn red (`TRIPPED`).
- Primary (`order-service`) continues returning HTTP `200 OK`!

### 3. Exact Rollback Procedure
```bash
# Restore original healthy shadow-service manifest
kubectl apply -f config/samples/test-services.yaml
kubectl rollout status deployment/shadow-service -n default

# Re-apply session once shadow-service is healthy again
shadowcast session apply <session-id>
```

---

## Verification Checklist

| Area | Check | Status |
| :--- | :--- | :--- |
| Grafana | `grafana-dashboard.json` valid JSON, UID `shadowcast-live`, 3 variables, all panels | Validated locally (`jq` + Python) |
| Grafana | Auto-provisioned via Helm `.Files.Get` with label `grafana_dashboard: "1"` | Validated via `helm template` |
| Prometheus | `shadowcast-active-sessions` HTTP SD job (5s refresh) + `shadowcast-control-plane` `/metrics` job | Validated via `helm template` + YAML parse |
| Backend | `/api/v1/prometheus/targets` emits separate Envoy (`/stats/prometheus`) and Diferencia (`/metrics`) target groups | Verified live against FastAPI |
| Backend | `/metrics` exposes `shadowcast_session_*` gauges without leaking tokens | Verified live against FastAPI |
| Backend | `build_grafana_url()` properly URL-encodes `session_id`, `primary_host`, `shadow_host` | Verified live against FastAPI |
| CLI | `shadowcast grafana <session-id>` validates URL & checks Grafana reachability | Verified locally |
| GTK4 | Live session load, `Open Grafana ↗`, telemetry matrix, CB banners | Verified live against FastAPI |
| Script | `scripts/generate-demo-traffic.sh` syntax & bounded rate cap | Validated with `bash -n` |
| Cluster E2E | Live Kind scraping by Prometheus & Grafana browser render | **Pending running cluster** (no Kind cluster currently running on this host) |
