# ShadowCast

**Zero-Risk Kubernetes Traffic Shadowing, Differential Observability, and Release Validation Platform**

[![Kubernetes](https://img.shields.io/badge/Kubernetes-v1.30%20%2F%20Kind-326CE5?logo=kubernetes&logoColor=white)](https://kubernetes.io/)
[![Go](https://img.shields.io/badge/Go-1.26.0-00ADD8?logo=go&logoColor=white)](go.mod)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](backend/requirements.txt)
[![Envoy](https://img.shields.io/badge/Envoy-v1.28.0-AC6199?logo=envoyproxy&logoColor=white)](charts/shadowcast/templates/envoy-deployment.yaml)
[![Helm](https://img.shields.io/badge/Helm-Chart%20v0.1.0-0F1689?logo=helm&logoColor=white)](charts/shadowcast/Chart.yaml)
[![GTK4](https://img.shields.io/badge/Desktop-GTK4%20%2B%20Libadwaita-4A86CF?logo=gnome&logoColor=white)](desktop-gtk/README.md)
[![CI](https://img.shields.io/badge/GitHub%20Actions-Lint%20%7C%20Tests%20%7C%20E2E-2088FF?logo=githubactions&logoColor=white)](.github/workflows/)

ShadowCast is an open-source Kubernetes traffic-shadowing and differential observability platform that validates candidate microservice releases against real traffic **without affecting end-user responses**. Unlike ordinary monitoring tools that only detect failures after live users hit them, ShadowCast isolates candidate services from the response path: **Envoy Proxy** serves 100% of responses from the primary workload while asynchronously mirroring requests for comparison via **Diferencia**. A **FastAPI control plane** and **Go Kubernetes operator** (`ShadowPolicy` CRD) coordinate mirroring policies and safety guardrails, while **Prometheus** (with automatic HTTP service discovery) and **Grafana** provide live telemetry accessible from the **CLI** and native **GTK4 + Libadwaita desktop cockpit**.

> **Status note:** This README documents the **actual implemented code** in this repository. Broader product ideas described in [PRD.md](PRD.md) (such as SurrealDB `LIVE SELECT` or GitOps canary promotion) are planned/aspirational and explicitly separated under [Future Improvements](#22-future-improvements).

---

## Table of Contents

1. [Problem Statement](#1-problem-statement)
2. [Project Objectives & Motivation](#2-project-objectives--motivation)
3. [Key Features](#3-key-features)
4. [Architecture Overview](#4-architecture-overview)
5. [Technology Stack](#5-technology-stack)
6. [How Traffic Mirroring Works](#6-how-traffic-mirroring-works)
7. [Kubernetes Operator & ShadowPolicy CRD](#7-kubernetes-operator--shadowpolicy-crd)
8. [API Documentation & Endpoints](#8-api-documentation--endpoints)
9. [Prometheus & Grafana Observability](#9-prometheus--grafana-observability)
10. [Grafana Dashboard & Screenshots](#10-grafana-dashboard--screenshots)
11. [Desktop Application & CLI Launcher](#11-desktop-application--cli-launcher)
12. [Repository Directory Structure](#12-repository-directory-structure)
13. [System Requirements & Prerequisites](#13-system-requirements--prerequisites)
14. [Installation & Setup](#14-installation--setup)
15. [Step-by-Step Execution Guide](#15-step-by-step-execution-guide)
16. [Demo Traffic Generation](#16-demo-traffic-generation)
17. [Verification & Health Checks](#17-verification--health-checks)
18. [Troubleshooting](#18-troubleshooting)
19. [Security Considerations](#19-security-considerations)
20. [Contributing](#20-contributing)
21. [License & Author](#21-license--author)
22. [Future Improvements](#22-future-improvements)

---

## 1. Problem Statement

Shipping backend changes to production involves a painful trade-off:

- **Synthetic staging tests miss production reality:** QA environments rarely reproduce real query cardinality, concurrency bursts, header combinations, or malformed client payloads.
- **Canary releases still carry a blast radius:** Routing even 1–5% of live users to an unverified build exposes real customers to HTTP `5xx` errors and latency spikes.
- **Strict JSON diffing creates alert fatigue:** Candidate versions legitimately add fields or change formatting; validation needs to emphasize HTTP `2xx` stability, latency percentiles, and mismatch visibility alongside configurable ignored fields.
- **Manual observability wiring slows down testing:** Editing Prometheus scrape configs and building Grafana filters for every test session adds friction and invites mistakes.

ShadowCast addresses this by isolating candidate services from the user response path, managing mirroring declaratively via Kubernetes CRDs, automating Prometheus target discovery via HTTP SD, and protecting shadow workloads with an automated 5-second circuit-breaker watchdog.

---

## 2. Project Objectives & Motivation

- **Zero user impact:** Primary services handle 100% of user-facing responses; mirrored traffic runs asynchronously.
- **Declarative Kubernetes control:** Define mirroring intent through the namespaced `ShadowPolicy` CRD (`traffic.shadowcast.io/v1alpha1`).
- **Automated observability:** Register active sessions with Prometheus automatically using `http_sd_configs` (5s refresh) and deep-link directly into a pre-filtered, auto-provisioned Grafana dashboard.
- **Operator-friendly workflows:** Drive the full lifecycle from a single CLI (`shadowcast`), a native Linux desktop app (`ShadowCast Cockpit`), or a one-click launcher (`scripts/shadowcast-app.sh`).
- **Safety guardrails:** Enforce Bearer token auth, SSRF validation, header stripping defaults, and automatic `5xx` circuit breaking.

---

## 3. Key Features

### Implemented in Repository
- **Go Kubernetes Operator (`cmd/main.go`):** Kubebuilder v4 / controller-runtime reconciler for `ShadowPolicy` CRDs with an embedded **Envoy xDS v3 gRPC server** (`:18000`), health probes (`:8081`), and Prometheus controller metrics (`shadowcast_active_policies_total`, `shadowcast_reconcile_total`, `shadowcast_xds_snapshot_updates_total`).
- **FastAPI Control Plane (`backend/`):** Bearer-token-authenticated REST API managing session lifecycle, JSON-file persistence (`backend/data/sessions.json`), Kubernetes CRD synchronization (`k8s_bridge.py`), SSRF/DNS pre-flight validation (`security.py`), PromQL aggregation, control-plane `/metrics`, and Grafana URL generation (`telemetry.py`).
- **Automatic Prometheus HTTP Service Discovery:** `GET /api/v1/prometheus/targets` emits separate target groups for Envoy (`/stats/prometheus`) and Diferencia (`/metrics`) with `session_id`, `workspace`, `primary_host`, `shadow_host`, and `component` labels.
- **Auto-Provisioned Grafana Dashboard (`shadowcast-live`):** Helm ConfigMap embeds `charts/shadowcast/dashboards/grafana-dashboard.json` (dark theme, 5s refresh, 3 dynamic variables, 8 panels).
- **5-Second Circuit Breaker Watchdog:** `APScheduler` job in `backend/app/main.py` checks Shadow `5xx` error rates every 5 seconds; if the rate exceeds the session threshold (default `0.20` = 20%), it sets `mirrorPercentage` to `0`, transitions the session to `CIRCUIT_BREAKER_TRIPPED`, removes active HTTP SD targets, and logs an anomaly.
- **ShadowCast CLI (`cli/`):** Typer + Rich installable CLI sharing `~/.config/shadowcast/config.toml` with the desktop app (`login`, `status`, `preflight`, `session create/list/apply/pause/percent/delete`, `metrics`, `grafana`).
- **Native GTK4 + Libadwaita Desktop App (`desktop-gtk/`):** Genuine Ubuntu/GNOME desktop cockpit (`io.shadowcast.Desktop`) featuring **Sessions & Control**, **New Session & Pre-Flight**, and **Live Telemetry** (with Cairo RPS chart distinguishing overlapping Primary solid blue `#3B82F6` vs. Shadow dashed purple `#A855F7` series).
- **One-Click Stack Launcher (`scripts/shadowcast-app.sh`):** Manages FastAPI, Go operator, Kubernetes port-forwards, **automatic Envoy port-forward recovery** (`10s` monitor checking `/ready == LIVE`), single-instance locking, port-conflict protection, and ownership-tracked cleanup on exit.
- **Controlled Traffic Generator (`scripts/generate-demo-traffic.sh`):** Bounded (1–20 RPS) curl-based traffic generator with graceful `SIGINT`/`SIGTERM` shutdown.
- **Packaging & CI:** Helm chart (`charts/shadowcast/`), Kustomize manifests (`config/`), standalone deploy YAMLs (`deploy/`), Prometheus alerting rules (`shadowcast-alerts.yaml`), and GitHub Actions workflows (`lint.yml`, `test.yml`, `test-e2e.yml`).

### Legacy / Parallel Components Also Present
- **Go REST API (`cmd/api/main.go`, default `:8090`):** Serves `/api/v1/policies`, `/api/v1/services`, and `/api/v1/metrics/overview` for the optional React/Vite web UI (`ui/`). It is separate from the FastAPI control plane (`:8000`) used by `cli/` and `desktop-gtk/`.
- **Note:** The React/Vite UI (`ui/`) uses a static placeholder bar chart on its overview screen and targets `http://localhost:8090/api/v1`; for live session management, telemetry, and Grafana deep links, use the **ShadowCast CLI** and **GTK4 Cockpit**.

---

## 4. Architecture Overview

Editable Mermaid source is stored in [docs/architecture.mmd](docs/architecture.mmd).

```mermaid
flowchart TB
    subgraph Clients["Operator & Developer Interfaces"]
        CLI["ShadowCast CLI<br/>(cli/ — Typer + Rich)"]
        GTK["ShadowCast Cockpit<br/>(desktop-gtk/ — GTK4 + Libadwaita)"]
        CFG["Shared Config<br/>~/.config/shadowcast/config.toml<br/>(Bearer Token + Server URL)"]
        CLI -.-> CFG
        GTK -.-> CFG
    end

    subgraph ControlPlane["Control Plane (FastAPI — Port 8000)"]
        API["FastAPI Backend<br/>(backend/app/main.py)<br/>SSRF Firewall • sessions.json • /metrics"]
        WD["5s Circuit Breaker Watchdog<br/>(APScheduler + PromQL)"]
        SD["HTTP Service Discovery<br/>GET /api/v1/prometheus/targets"]
        API --- WD
        API --- SD
    end

    subgraph Kubernetes["Kubernetes Cluster & Data Plane"]
        OP["Go Kubernetes Operator<br/>(cmd/main.go • xDS gRPC :18000 • Metrics :8082)"]
        CRD["ShadowPolicy CRD<br/>traffic.shadowcast.io/v1alpha1"]
        ENVOY["Envoy Proxy Data Plane<br/>Ingress :10001 • Admin/Metrics :9901"]
        PRI["Primary Service<br/>order-service :8080<br/>(100% Live User Response)"]
        SHAD["Shadow Service<br/>shadow-service :8080<br/>(Async Mirror • Zero User Impact)"]
        DIFF["Diferencia Comparator<br/>Proxy :8080 • Metrics :8060"]
        CRD --> OP
        OP -->|xDS Snapshot| ENVOY
        ENVOY -->|100% Sync| PRI
        ENVOY -.->|Async Mirror| SHAD
        ENVOY -.->|Async Diff| DIFF
        DIFF -.-> PRI
        DIFF -.-> SHAD
    end

    subgraph Observability["Observability Plane"]
        PROM["Prometheus :9090<br/>http_sd_configs (5s refresh)"]
        GRAF["Grafana :3000 → svc:80<br/>Auto-Provisioned Dashboard<br/>uid: shadowcast-live"]
        PROM --> GRAF
    end

    CLI -->|HTTP + Bearer Token| API
    GTK -->|HTTP + Bearer Token| API
    API -->|Upsert / Patch / Zero %| CRD
    SD -.->|Discovers Envoy :9901 & Diferencia :8060| PROM
    API -->|/metrics gauges| PROM
    OP -->|/metrics controller gauges| PROM
    ENVOY -->|/stats/prometheus| PROM
    DIFF -->|/metrics| PROM
    PROM -->|PromQL| WD
    WD -.->|If Shadow 5xx > threshold: mirrorPercentage = 0| CRD
    API -->|Deep Link with var-session_id| GRAF
    CLI -->|shadowcast grafana| GRAF
    GTK -->|Open Grafana Button| GRAF
```

### Component & Port Matrix

| Component | Entry Point / K8s Service | Port(s) | Protocol / Path |
| :--- | :--- | :--- | :--- |
| FastAPI Control Plane | `backend/app/main.py` | `8000` | HTTP REST, `/healthz`, `/metrics`, `/api/v1/prometheus/targets` |
| Go Operator (xDS) | `cmd/main.go` | `18000` | gRPC (Envoy xDS v3 ADS/EDS/CDS/RDS/LDS) |
| Go Operator (Probes) | `cmd/main.go` | `8081` | HTTP (`/healthz`, `/readyz`) |
| Go Operator (Metrics) | `cmd/main.go` | `8082` (local HTTP flag) | HTTP `/metrics` (disabled by default via `--metrics-bind-address=0`) |
| Go REST API (legacy/UI) | `cmd/api/main.go` | `8090` | HTTP REST (`/api/v1/policies`, `/api/v1/metrics/overview`) |
| Envoy Proxy | `svc/envoy-service` | `10001` (ingress), `9901` (admin) | HTTP, `/ready`, `/stats/prometheus` |
| Diferencia | `svc/diferencia` | `8080` (proxy), `8060` (metrics) | HTTP, `/metrics` |
| Primary / Shadow Apps | `svc/order-service`, `svc/shadow-service` | `8080` | HTTP |
| Prometheus | `svc/prometheus-service` | `9090` | HTTP, `/-/ready`, `/api/v1/targets` |
| Grafana | `svc/grafana` | Service `80` (forwarded `3000:80`) | HTTP, `/api/health` |

> **Port mismatch note:** Port `18000` is the Go operator's **gRPC** xDS server, not the REST API. `shadowcast` CLI and `shadowcast-gtk` always connect to the FastAPI control plane on port `8000`.

---

## 5. Technology Stack

| Layer | Technology / Library | Source |
| :--- | :--- | :--- |
| Kubernetes Operator | Go `1.26.0`, Kubebuilder v4, `controller-runtime v0.25.0`, `k8s.io/client-go v0.37.0` | [go.mod](go.mod) |
| Envoy Control Plane | `github.com/envoyproxy/go-control-plane v0.14.0` (xDS v3) | [internal/xds/](internal/xds/) |
| Data Plane Proxy | Envoy Proxy `v1.28.0` | [charts/shadowcast/templates/envoy-deployment.yaml](charts/shadowcast/templates/envoy-deployment.yaml) |
| Differential Comparator | Python `3.9-slim`, Flask, Requests, `prometheus_client` (inline manifest) | [charts/shadowcast/templates/diferencia-deployment.yaml](charts/shadowcast/templates/diferencia-deployment.yaml) |
| FastAPI Control Plane | Python `3.10+` (`3.12-slim` Dockerfile), FastAPI, Uvicorn, Pydantic v2, HTTPX, Kubernetes Python SDK, APScheduler | [backend/requirements.txt](backend/requirements.txt) |
| CLI | Typer, Rich, HTTPX, `tomli-w` | [cli/pyproject.toml](cli/pyproject.toml) |
| Desktop Cockpit | Python `3.10+`, GTK4, Libadwaita, PyGObject, PyCairo, HTTPX | [desktop-gtk/pyproject.toml](desktop-gtk/pyproject.toml) |
| Optional Web UI | React `19.3`, Vite `8.3`, TypeScript `6.0`, Tailwind CSS `4.3`, `lucide-react` | [ui/package.json](ui/package.json) |
| Observability | Prometheus `v2.45.0`, Grafana (`13.4.1-distroless` observed in cluster, Helm sidecar `grafana_dashboard: "1"`) | [charts/shadowcast/](charts/shadowcast/) |
| Packaging & CI | Helm v3/v4, Kustomize, Kind, GitHub Actions, `golangci-lint` | [.github/workflows/](.github/workflows/) |

---

## 6. How Traffic Mirroring Works

1. A user creates and applies a session via the **CLI** or **GTK4 Cockpit**.
2. The **FastAPI backend** validates URLs against SSRF rules, persists the session in `backend/data/sessions.json`, and upserts a `ShadowPolicy` CRD via the Kubernetes Python SDK.
3. The **Go Operator** watches `ShadowPolicy`, builds an Envoy xDS v3 snapshot (`internal/xds/snapshot.go`, `internal/xds/builder.go`) with `RequestMirrorPolicies` (`Numerator: mirrorPercentage`, `Denominator: HUNDRED`), and pushes it over gRPC (`:18000`) to node ID `shadowcast-envoy`.
4. **Envoy Proxy** forwards 100% of live traffic synchronously to the primary cluster (`order-service`) and returns only its response to the caller.
   - In the Helm chart's static bootstrap ([envoy-config.yaml](charts/shadowcast/templates/envoy-config.yaml)), Envoy mirrors traffic to `diferencia-service` and strips `authorization` and `cookie` headers via `request_headers_to_remove`.
5. **Diferencia** ([diferencia/app.py](diferencia/app.py)) forwards requests with their original HTTP method (`GET`/`POST`/`PUT`/`PATCH`/`DELETE`/`HEAD`/`OPTIONS`), query parameters, body, and an explicit non-sensitive header allowlist (stripping `Authorization`, `Cookie`, and hop-by-hop headers), performs deep JSON comparison honoring `ignoredFields`, classifies diffs (`IDENTICAL`, `STATUS_MISMATCH`, `MISSING_FIELD`, `EXTRA_FIELD`, `BODY_MISMATCH`, `HEADER_MISMATCH`, `LATENCY_REGRESSION`, `REQUEST_FAILURE`), and exposes `diferencia_requests_total`, `diferencia_mismatches_total`, `diferencia_classifications_total`, `diferencia_skipped_total`, and `diferencia_upstream_latency_ms`.
6. **Prometheus** scrapes Envoy (`:9901/stats/prometheus`), Diferencia (`:8060/metrics`), FastAPI (`:8000/metrics`), and the Go operator (`:8082/metrics`).
7. The **5-second watchdog** queries Prometheus for Shadow `5xx` rate; if it exceeds `circuit_breaker_threshold` (default `0.20`), it patches `mirrorPercentage` to `0`, sets status to `CIRCUIT_BREAKER_TRIPPED`, and stops exposing active-session HTTP SD targets.

> **Important architectural nuance:** `charts/shadowcast/templates/envoy-config.yaml` currently uses static Envoy clusters (`order-service` and `diferencia-service`), while the Go operator pushes dynamic xDS snapshots on port `18000` (listener port `10000`) for Envoy instances configured to consume ADS/xDS (`config/envoy/`). Verify which Envoy config mode you deploy when testing dynamic policy changes end-to-end.

### HTTP & gRPC Support Status

| Protocol | Data-Plane Traffic Mirroring | Evidence in Repository |
| :--- | :--- | :--- |
| **HTTP / HTTP/1.1** | **Implemented** | `envoy.filters.network.http_connection_manager` (`AUTO` codec) with `RequestMirrorPolicies` in both `internal/xds/builder.go` and `charts/shadowcast/templates/envoy-config.yaml`; HTTP header matching; FastAPI `HttpUrl` validation; Flask/Requests HTTP comparison in Diferencia. |
| **gRPC / HTTP/2 (workloads)** | **Not implemented** | No `.proto` files for application workloads, no `application/grpc` routes/matchers, no `http2_protocol_options` on upstream application clusters in `internal/xds/builder.go` or `envoy-config.yaml`, no gRPC support in Diferencia, and no gRPC mirroring tests. |

> **Clarification on gRPC references in code:** `google.golang.org/grpc`, `grpc_services`, and `http2_protocol_options` appear **only** on the **control-plane** xDS connection between Envoy ([config/envoy/envoy-bootstrap.yaml](config/envoy/envoy-bootstrap.yaml)) and the Go operator ([internal/xds/server.go](internal/xds/server.go), port `18000`). `google.golang.org/protobuf` is used solely to marshal Envoy xDS resources. Until data-plane gRPC mirroring is implemented, avoid advertising gRPC traffic shadowing in the GitHub repository description.

---

## 7. Kubernetes Operator & ShadowPolicy CRD

- **API Group / Version / Kind:** `traffic.shadowcast.io/v1alpha1` / `ShadowPolicy` (Namespaced)
- **Source Schema:** [api/v1alpha1/shadowpolicy_types.go](api/v1alpha1/shadowpolicy_types.go)
- **Controller:** [internal/controller/shadowpolicy_controller.go](internal/controller/shadowpolicy_controller.go)
- **Fallback behavior:** On `ShadowPolicy` deletion, the controller pushes a primary-only fallback xDS snapshot (`xds.BuildFallbackSnapshot`).

Sample manifest ([config/samples/traffic_v1alpha1_shadowpolicy.yaml](config/samples/traffic_v1alpha1_shadowpolicy.yaml)):

```yaml
apiVersion: traffic.shadowcast.io/v1alpha1
kind: ShadowPolicy
metadata:
  name: shadowpolicy-sample
  namespace: default
spec:
  sourceService: order-service
  targetService: shadow-service
  mirrorPercentage: 100
  headers:
    - name: "x-shadow-test"
      exact: "true"
```

| Field | Type | Description |
| :--- | :--- | :--- |
| `spec.sourceService` | `string` | Primary Kubernetes service name |
| `spec.targetService` | `string` | Candidate shadow Kubernetes service name |
| `spec.mirrorPercentage` | `int32` | Traffic fraction to mirror (`0–100`, capped at `100` in xDS builder) |
| `spec.ignoredFields` | `[]string` | Optional response fields to ignore during diffing |
| `spec.headers` | `[]HeaderMatch` | Optional header matchers (`name`, `value`, `exact`) |
| `status.active` | `bool` | Set `true` after successful snapshot reconciliation |
| `status.totalRequestsMirrored` | `int64` | Cumulative requests dispatched by Envoy to the policy's shadow cluster (`envoy_cluster_upstream_rq_total` via `--prometheus-url` or Envoy `/stats` via `--envoy-admin-url`), updated every `--mirror-stats-interval` (default `15s`) with monotonic reset handling; see limitations below |
| `status.conditions` | `[]metav1.Condition` | Standard Kubernetes condition list |

---

## 8. API Documentation & Endpoints

### FastAPI Control Plane (`backend/app/main.py`, default `:8000`)

Authenticated endpoints require `Authorization: Bearer <SHADOWCAST_API_TOKEN>`.

| Method | Endpoint | Auth | Purpose |
| :--- | :--- | :---: | :--- |
| `GET` | `/healthz` | No | Returns `status`, `k8s_connected`, `active_sessions` |
| `GET` | `/metrics` | No | Prometheus gauges for session state, mirror %, and circuit-breaker state |
| `GET` | `/api/v1/prometheus/targets` | No | Prometheus HTTP SD target groups for all `ACTIVE` sessions |
| `GET` | `/api/v1/auth/verify` | Bearer | Validates token and returns `k8s_connected` and `total_sessions` |
| `GET` | `/api/v1/cluster/services` | Bearer | Lists Kubernetes services in `SHADOWCAST_NAMESPACE` |
| `POST` | `/api/v1/validation/preflight` | Bearer | SSRF validation + DNS + HTTP reachability/latency probe |
| `POST` | `/api/v1/sessions` | Bearer | Creates a session in `INITIALIZED` state (`201 Created`) |
| `GET` | `/api/v1/sessions` | Bearer | Lists all sessions (refreshes `grafana_url` dynamically) |
| `GET` | `/api/v1/sessions/{session_id}` | Bearer | Retrieves a single session with refreshed `grafana_url` |
| `POST` | `/api/v1/sessions/{session_id}/apply` | Bearer | Upserts `ShadowPolicy`, marks `ACTIVE`, activates Prometheus SD & Grafana URL |
| `POST` | `/api/v1/sessions/{session_id}/pause` | Bearer | Sets CRD `mirrorPercentage` to `0`, marks `PAUSED`, removes SD targets |
| `PATCH` | `/api/v1/sessions/{session_id}/percentage` | Bearer | Updates `mirror_percentage` (`0–100`) and syncs if `ACTIVE` |
| `DELETE` | `/api/v1/sessions/{session_id}` | Bearer | Deletes `ShadowPolicy` CRD and removes the session |
| `GET` | `/api/v1/sessions/{session_id}/metrics?window=300` | Bearer | PromQL aggregation (RPS, 2xx %, 5xx rate, P50/P95/P99, Apdex, mismatches, delta) |
| `GET` | `/api/v1/sessions/{session_id}/timeseries?minutes=15` | Bearer | Primary vs Shadow RPS range query for charts |
| `GET` | `/api/v1/anomalies?session_id=...` | Bearer | Lists recorded circuit-breaker / anomaly events |

### Legacy Go REST API (`cmd/api/main.go`, default `:8090`)

Used by `ui/`: `GET /api/v1/health`, `GET /api/v1/services`, `GET /api/v1/policies`, `POST /api/v1/policies`, `PATCH /api/v1/policies/{namespace}/{name}`, `DELETE /api/v1/policies/{namespace}/{name}`, `GET /api/v1/metrics/overview`.

### Environment Variables (`backend/app/config.py`)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `SHADOWCAST_API_TOKEN` | *(required in prod)* | Bearer token required by CLI and GTK4; production startup fails closed when missing, weak (<16 chars), or set to the legacy placeholder. See [docs/SECURITY.md](docs/SECURITY.md). |
| `SHADOWCAST_DATA_DIR` | `backend/data` | Directory storing `sessions.json` |
| `SHADOWCAST_NAMESPACE` | `default` | Target Kubernetes namespace for `ShadowPolicy` & service discovery |
| `PROMETHEUS_URL` | `http://localhost:9090` | Prometheus base URL for PromQL queries |
| `GRAFANA_URL` | `http://localhost:3000` | Grafana base URL for deep links |
| `GRAFANA_DASHBOARD_UID` | `shadowcast-live` | Grafana dashboard UID |
| `GRAFANA_ORG_ID` | `1` | Grafana `orgId` query parameter |
| `ENVOY_METRICS_TARGET` | `envoy-service.default.svc.cluster.local:9901` | Envoy target emitted in HTTP SD |
| `ENVOY_METRICS_PATH` | `/stats/prometheus` | Envoy Prometheus scrape path |
| `ENVOY_SHADOW_CLUSTER` | `diferencia-service` | Short Envoy cluster name mapped for `.svc.cluster.local` shadow URLs |
| `DIFERENCIA_METRICS_TARGET` | `diferencia.default.svc.cluster.local:8060` | Diferencia target emitted in HTTP SD |
| `DIFERENCIA_METRICS_PATH` | `/metrics` | Diferencia Prometheus scrape path |

---

## 9. Prometheus & Grafana Observability

### Prometheus Scrape Jobs (`charts/shadowcast/templates/prometheus-setup.yaml`)

- **`kubernetes-pods`:** Scrapes pods annotated with `prometheus.io/scrape: "true"` (Envoy `:9901/stats/prometheus`, Diferencia `:8060/metrics`).
- **`shadowcast-active-sessions`:** Uses `http_sd_configs` (`refresh_interval: 5s`) polling `values.yaml` `backend.httpSdUrl` (`http://172.18.0.1:8000/api/v1/prometheus/targets` for Kind). Emits **two separate target groups** per active session so Envoy uses `/stats/prometheus` and Diferencia uses `/metrics`, labeled with `session_id`, `workspace`, `primary_host`, `shadow_host`, and `component`.
- **`shadowcast-control-plane`:** Scrapes FastAPI `/metrics` (`shadowcast_session_state`, `shadowcast_session_mirror_percentage`, `shadowcast_session_configured_mirror_percentage`, `shadowcast_session_circuit_breaker_tripped`, `shadowcast_session_circuit_breaker_threshold`).
- **`shadowcast-controller-local`:** Optional target (`prometheus.controllerTarget`, default `172.18.0.1:8082`) for scraping Go operator metrics (`shadowcast_active_policies_total`, `shadowcast_reconcile_total`, `shadowcast_xds_snapshot_updates_total`). Set to `""` when running in-cluster.

> **Kind networking note:** `172.18.0.1` is the default Docker bridge gateway for Kind on Linux; verify your bridge IP with `ip -4 addr show` and adjust `charts/shadowcast/values.yaml` if your environment differs.

### Alerting Rules (`shadowcast-alerts.yaml` & Helm `prometheus-rules.yaml`)
- **`ShadowTrafficDrift` (warning):** Fires when shadow traffic drops below 90% of primary traffic for `1m`.
- **`ShadowServiceHighErrorRate` (critical):** Fires when shadow HTTP `5xx` error rate exceeds 5% for `1m`.

*(Note: Alert rules require Prometheus Operator `PrometheusRule` CRD support to be evaluated automatically.)*

---

## 10. Grafana Dashboard & Screenshots

The dashboard [charts/shadowcast/dashboards/grafana-dashboard.json](charts/shadowcast/dashboards/grafana-dashboard.json) is auto-provisioned by [charts/shadowcast/templates/grafana-dashboard.yaml](charts/shadowcast/templates/grafana-dashboard.yaml) using `.Files.Get` with label `grafana_dashboard: "1"`:

- **UID:** `shadowcast-live`
- **Title:** `ShadowCast Live Traffic Observability`
- **Variables:** `session_id` (from `shadowcast_session_state`), `primary_host` & `shadow_host` (from Envoy `envoy_cluster_name` in `shadowcast-active-sessions`)
- **Panels (8 total):**
  1. **Primary vs Shadow RPS** (`envoy_cluster_upstream_rq_total`)
  2. **2xx Success Rate (%)** (`envoy_cluster_upstream_rq_xx`)
  3. **Latency Comparison — P50 / P95 / P99** (`envoy_cluster_upstream_rq_time_bucket`)
  4. **Shadow 5xx Error Rate** with **20% circuit-breaker threshold line**
  5. **Diferencia Mismatches** (`diferencia_mismatches_total`, rate & cumulative)
  6. **Circuit Breaker Status** (`INITIALIZED` / `ACTIVE` / `PAUSED` / `TRIPPED`)
  7. **Active Mirror Percentage** (0–100% gauge)
  8. **Circuit Breaker Tripped Flag** (`HEALTHY` / `CIRCUIT BREAKER TRIPPED`)

`build_grafana_url()` in [backend/app/telemetry.py](backend/app/telemetry.py) automatically maps `.svc.cluster.local` / `.svc` service URLs to short Envoy cluster names (`order-service`, `diferencia-service`) while leaving external URLs intact, producing properly URL-encoded deep links.

### Screenshots (Placeholders)

> Replace these placeholders with captured images from your running environment before publishing a showcase post.

- **ShadowCast Cockpit (GTK4 — Sessions & Control):** `<!-- ![Sessions & Control](docs/screenshots/cockpit-sessions.png) -->`
- **ShadowCast Cockpit (GTK4 — Live Telemetry & Primary/Shadow RPS chart):** `<!-- ![Live Telemetry](docs/screenshots/cockpit-telemetry.png) -->`
- **Grafana (`shadowcast-live` dashboard):** `<!-- ![Grafana Dashboard](docs/screenshots/grafana-shadowcast-live.png) -->`
- **Prometheus Targets (9/9 UP):** `<!-- ![Prometheus Targets](docs/screenshots/prometheus-targets.png) -->`

---

## 11. Desktop Application & CLI Launcher

### ShadowCast Cockpit (`desktop-gtk/`)
Native **GTK4 + Libadwaita** Ubuntu desktop app (`io.shadowcast.Desktop`) documented in [desktop-gtk/README.md](desktop-gtk/README.md):
- **Sessions & Control:** Search/filter sessions, `Gtk.Scale` + **Apply %**, **Apply**, **Pause**, **Delete** (confirmation dialog), **Telemetry**, and **Open Grafana ↗**.
- **New Session & Pre-Flight:** Authoritative backend SSRF/DNS/HTTP validation, K8s service quick-fill, double-click guarded creation.
- **Live Telemetry:** Primary vs Shadow comparison matrix, circuit-breaker banner, anomaly list, and Cairo RPS chart (solid blue `#3B82F6` Primary with 15% translucent fill; dashed purple `#A855F7` Shadow `[6, 4]` with no fill so identical throughput values stay distinguishable).

### One-Click Stack Launcher (`scripts/shadowcast-app.sh`)
Automatically starts (or reuses if already healthy) and cleanly cleans up **only processes it started**:
1. Checks Kubernetes cluster connectivity and deployment readiness (`prometheus-server`, `envoy-proxy`, `grafana`).
2. Starts FastAPI (`0.0.0.0:8000`, logs to `/tmp/shadowcast-backend.log`).
3. Safely checks ports `8081`/`8082` ownership (never uses broad `pkill`) and starts the Go operator in its own `setsid` process group (`go run ./cmd/main.go --health-probe-bind-address=:8081 --metrics-bind-address=:8082 --metrics-secure=false`, logs to `/tmp/shadowcast-operator.log`).
4. Starts missing Kubernetes port-forwards (`svc/prometheus-service` `9090:9090`, `svc/envoy-service` `10001:10001 9901:9901`, `svc/grafana` `3000:80`).
5. **Automatic Envoy port-forward recovery:** Checks `http://127.0.0.1:9901/ready` for literal `LIVE` and `http://127.0.0.1:10001/` reachability at startup; runs a background monitor every `10s` (`SHADOWCAST_ENVOY_MONITOR_INTERVAL`) that replaces stale/dead `svc/envoy-service` tunnels automatically without restarting other services (logs to `/tmp/shadowcast-envoy-port-forward.log`).
6. Verifies all health endpoints before launching `shadowcast-gtk`. Traffic generation remains manual.

### ShadowCast CLI (`cli/`)

| Command | Purpose |
| :--- | :--- |
| `shadowcast login --server <URL> --token <TOKEN> [--workspace default]` | Save shared credentials to `~/.config/shadowcast/config.toml` (`0600`) |
| `shadowcast status` | Verify auth, K8s connectivity, and list cluster services |
| `shadowcast preflight --primary <URL> --shadow <URL>` | Run backend SSRF + reachability checks |
| `shadowcast session create --name <NAME> --primary <URL> --shadow <URL> [--percent 25] [--apply]` | Create (and optionally apply) a session |
| `shadowcast session list` | List all persisted sessions |
| `shadowcast session apply <session-id>` | Activate CRD, Prometheus SD, and Grafana deep link |
| `shadowcast session pause <session-id>` | Pause mirroring (`0%`) and remove SD targets |
| `shadowcast session percent <session-id> <0-100>` | Dynamically update mirror percentage |
| `shadowcast session delete <session-id>` | Delete session and `ShadowPolicy` CRD |
| `shadowcast metrics <session-id> [--watch] [--window 300]` | Show (or stream) Primary vs Shadow telemetry |
| `shadowcast grafana <session-id> [--open/--no-open]` | Validate Grafana reachability and open pre-filtered dashboard |

---

## 12. Repository Directory Structure

```text
ShadowCast/
├── api/v1alpha1/                # ShadowPolicy CRD Go types & generated DeepCopy
├── backend/                     # FastAPI control plane (:8000), SSRF guard, K8s bridge, telemetry
│   ├── app/                     # config.py, k8s_bridge.py, main.py, security.py, telemetry.py
│   ├── Dockerfile
│   └── requirements.txt
├── charts/shadowcast/           # Helm chart (CRDs, Envoy, Diferencia, Prometheus, Grafana dashboard)
│   ├── dashboards/grafana-dashboard.json
│   ├── templates/
│   └── values.yaml
├── cli/                         # Installable Typer + Rich CLI (`shadowcast`)
├── cmd/
│   ├── main.go                  # Go Kubernetes operator & Envoy xDS gRPC server (:18000)
│   └── api/main.go              # Legacy/alternative Go REST API (:8090) for ui/
├── config/                      # Kubebuilder Kustomize manifests (CRDs, RBAC, manager, samples, envoy)
├── deploy/                      # Standalone Kubernetes YAML manifests
├── desktop-gtk/                 # Native GTK4 + Libadwaita ShadowCast Cockpit + pytest suite
├── docs/
│   ├── architecture.mmd         # Editable Mermaid architecture diagram
│   └── PHASE-4-DEMO-GUIDE.md    # LinkedIn 45–60s demo & reversible circuit-breaker guide
├── internal/
│   ├── controller/              # ShadowPolicyReconciler & envtest suite
│   ├── metrics/                 # Prometheus controller metrics
│   └── xds/                     # Envoy xDS v3 server, snapshot builder, and unit tests
├── scripts/
│   ├── shadowcast-app.sh        # One-click desktop stack launcher + Envoy recovery monitor
│   └── generate-demo-traffic.sh # Bounded HTTP traffic generator (1–20 RPS)
├── test/                        # Ginkgo E2E tests & utilities
├── ui/                          # Optional React + Vite + Tailwind web UI (targets :8090)
├── .github/workflows/           # CI: lint.yml, test.yml, test-e2e.yml
├── .golangci.yml                # golangci-lint v2 configuration
├── Dockerfile                   # Go controller container image build
├── GIT_GUIDE.md                 # Project-specific Git & GitHub workflow guide
├── Makefile                     # Kubebuilder build/test/lint/deploy targets
├── PRD.md                       # Product Requirements Document (includes future roadmap)
└── shadowcast-alerts.yaml       # PrometheusRule alerts
```

---

## 13. System Requirements & Prerequisites

- **OS:** Linux (Ubuntu recommended for the GTK4 + Libadwaita desktop app)
- **Go:** `1.26.0+` (matches `go.mod` and `k8s.io/apimachinery v0.37.0`)
- **Python:** `3.10+`
- **Container & Cluster Tools:** Docker, `kubectl`, Kind (for local cluster), Helm v3+
- **Desktop System Packages (Ubuntu, for `desktop-gtk/`):**
  ```bash
  sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1
  ```
- **Optional (for launcher desktop notifications / syntax checks):** `zenity` or `notify-send`, `curl`, `ss` (`iproute2`), `setsid`, `jq`

---

## 14. Installation & Setup

### 1. Clone the repository
```bash
git clone https://github.com/Neha874-ctrl/ShadowCast.git
cd ShadowCast
```

### 2. Set up the FastAPI backend & ShadowCast CLI virtualenv
```bash
python3 -m venv backend/.venv
backend/.venv/bin/pip install -r backend/requirements.txt
backend/.venv/bin/pip install -e ./cli
```

### 3. Set up the GTK4 desktop app virtualenv (inherits system GTK4/Libadwaita)
```bash
python3 -m venv --system-site-packages desktop-gtk/.venv
desktop-gtk/.venv/bin/pip install -e "./desktop-gtk[dev]"
```

### 4. Register the Ubuntu desktop launcher (optional one-click setup)
```bash
mkdir -p ~/.local/bin ~/.local/share/applications ~/.local/share/icons/hicolor/scalable/apps
ln -sf "$PWD/scripts/shadowcast-app.sh" ~/.local/bin/shadowcast-app.sh
cp desktop-gtk/shadowcast_gtk/assets/icons/hicolor/scalable/apps/io.shadowcast.Desktop.svg \
  ~/.local/share/icons/hicolor/scalable/apps/io.shadowcast.Desktop.svg

cat > ~/.local/share/applications/shadowcast.desktop <<EOF
[Desktop Entry]
Name=ShadowCast Cockpit
GenericName=Traffic Shadowing Monitor
Comment=Observability Cockpit for ShadowCast
Exec=$HOME/.local/bin/shadowcast-app.sh
Icon=$PWD/desktop-gtk/shadowcast_gtk/assets/icons/hicolor/scalable/apps/io.shadowcast.Desktop.svg
Terminal=false
Type=Application
Categories=Development;System;
StartupNotify=true
StartupWMClass=io.shadowcast.Desktop
EOF

update-desktop-database ~/.local/share/applications 2>/dev/null || true
gtk-update-icon-cache -f -t ~/.local/share/icons/hicolor 2>/dev/null || true
```

### 5. Authenticate the CLI & Desktop App (shared config)
```bash
export SHADOWCAST_API_TOKEN="<choose-a-strong-random-token>"
backend/.venv/bin/shadowcast login --server http://localhost:8000 --token "$SHADOWCAST_API_TOKEN"
```

This creates `~/.config/shadowcast/config.toml` with mode `0600`. Both `shadowcast` CLI and `shadowcast-gtk` read it automatically.

---

## 15. Step-by-Step Execution Guide

### Option A: One-Click Desktop Launch (Recommended)

1. Ensure your Kind cluster is running with the ShadowCast Helm chart and sample services deployed:
   ```bash
   kind create cluster --name shadowcast
   kubectl apply -f config/samples/test-services.yaml
   helm lint charts/shadowcast
   helm upgrade --install shadowcast charts/shadowcast -n default
   ```
   *(Ensure a Grafana release named `grafana` with sidecar dashboard watching label `grafana_dashboard: "1"` is deployed in `default`, or adjust `GRAFANA_SVC` / `SHADOWCAST_GRAFANA_PORT` for your setup.)*
2. Click **ShadowCast Cockpit** from the Ubuntu app menu/dock — or run:
   ```bash
   ~/.local/bin/shadowcast-app.sh
   ```
3. The launcher starts FastAPI (`:8000`), Go operator (`:8081`/`:8082`/`:18000`), and port-forwards (`:9090`, `:10001`/`:9901`, `:3000`), waits for readiness checks, starts the Envoy recovery monitor, and opens the GTK4 Cockpit.
4. Close the Cockpit window to automatically stop all launcher-owned processes (pre-existing services and Kubernetes pods remain untouched).

### Option B: Manual Terminal Workflow

```bash
# Terminal 1 — Go operator with HTTP metrics enabled on :8082
go run ./cmd/main.go --health-probe-bind-address=:8081 --metrics-bind-address=:8082 --metrics-secure=false

# Terminal 2 — Port-forwards
kubectl port-forward -n default svc/prometheus-service 9090:9090 &
kubectl port-forward -n default svc/envoy-service 10001:10001 9901:9901 &
kubectl port-forward -n default svc/grafana 3000:80 &

# Terminal 3 — FastAPI control plane (must match token in ~/.config/shadowcast/config.toml)
export SHADOWCAST_API_TOKEN="<same-token-as-config.toml>"
backend/.venv/bin/uvicorn app.main:app --app-dir backend --host 0.0.0.0 --port 8000

# Terminal 4 — Operate via CLI or GTK4 Cockpit
backend/.venv/bin/shadowcast session create \
  --name checkout-v2 \
  --primary http://order-service.default.svc.cluster.local:8080 \
  --shadow http://shadow-service.default.svc.cluster.local:8080 \
  --percent 25 \
  --apply
desktop-gtk/.venv/bin/shadowcast-gtk
```

*(If running on a machine without a cluster, pass `KUBECONFIG=/dev/null` to FastAPI to browse the UI in offline mode.)*

---

## 16. Demo Traffic Generation

Traffic generation is intentionally **manual** (never started by the desktop launcher). Use [scripts/generate-demo-traffic.sh](scripts/generate-demo-traffic.sh) (capped at 1–20 RPS for safety):

```bash
./scripts/generate-demo-traffic.sh --url http://127.0.0.1:10001/ --rps 5 --duration 60
```

Press `Ctrl+C` anytime to stop cleanly and view the `2xx` / `5xx` / `Other` summary. For a full 45–60 second recording script and a safe, reversible Shadow `500` circuit-breaker demonstration, see [docs/PHASE-4-DEMO-GUIDE.md](docs/PHASE-4-DEMO-GUIDE.md).

---

## 17. Verification & Health Checks

```bash
# Service readiness endpoints
curl -sf http://127.0.0.1:8000/healthz
curl -sf http://127.0.0.1:8000/metrics | head -n 5
curl -sf http://127.0.0.1:8081/healthz
curl -sf http://172.18.0.1:8082/metrics | grep -E "^shadowcast_"
curl -sf http://127.0.0.1:9090/-/ready
curl -sf http://127.0.0.1:9901/ready            # Expected: LIVE
curl -sf http://127.0.0.1:3000/api/health

# Prometheus HTTP SD output & target health
curl -sf http://127.0.0.1:8000/api/v1/prometheus/targets | jq .
curl -sf http://127.0.0.1:9090/api/v1/targets | jq -r '.data.activeTargets[] | "\(.labels.job): \(.health) (\(.scrapeUrl))"'

# Open pre-filtered Grafana dashboard from CLI
backend/.venv/bin/shadowcast grafana <session-id>

# Unit tests & validation
go mod verify
go build ./...
go test ./internal/controller/... ./internal/xds/... -count=1
desktop-gtk/.venv/bin/pytest desktop-gtk/tests -v
helm lint charts/shadowcast
bash -n scripts/shadowcast-app.sh scripts/generate-demo-traffic.sh
```

### Logs

| Component | Log File |
| :--- | :--- |
| Desktop launcher | `~/.local/state/shadowcast/launcher.log` |
| FastAPI control plane | `/tmp/shadowcast-backend.log` |
| Go operator | `/tmp/shadowcast-operator.log` |
| Envoy port-forward | `/tmp/shadowcast-envoy-port-forward.log` |
| Prometheus port-forward | `~/.local/state/shadowcast/prometheus-pf.log` |
| Grafana port-forward | `~/.local/state/shadowcast/grafana-pf.log` |

---

## 18. Troubleshooting

| Symptom | Likely Cause & Fix |
| :--- | :--- |
| Cockpit shows `DISCONNECTED` | FastAPI isn't running on `:8000`. Note: `:18000` is gRPC xDS, not the REST API. Start via `shadowcast-app.sh` or `uvicorn` on `:8000`. |
| Cockpit shows `AUTH ERROR (403)` | `SHADOWCAST_API_TOKEN` on the backend does not match `api_token` in `~/.config/shadowcast/config.toml`. |
| `shadowcast-controller-local` is `DOWN` (`172.18.0.1:8082`) | Controller started without `--metrics-bind-address=:8082 --metrics-secure=false` (defaults are `"0"` and `true`), or host bridge IP differs from `172.18.0.1`. |
| `bind: address already in use` on `:8081` / `:8082` | A previous Go operator is still running. Inspect with `ss -tlnp \| grep -E ':(8081\|8082)\b'` and stop only the stale ShadowCast process. |
| Envoy `/ready` fails or stops responding after pod restart | `shadowcast-app.sh` monitors `/ready` every 10s and replaces stale `svc/envoy-service` tunnels automatically; check `/tmp/shadowcast-envoy-port-forward.log`. |
| Grafana Envoy panels show `No data` | Envoy exposes short cluster names (`order-service`, `diferencia-service`) and creates `rq_xx` / `rq_time_bucket` series lazily after traffic flows. With `envoy-proxy` at 2 replicas, traffic must hit the pod that Prometheus scrapes (or scale to 1 replica for single-pod local port-forward tests). |
| Grafana sidecar reload logs `401` | If Grafana's stored admin password differs from its secret, the sidecar reload POST fails with 401; `grafana-config-dashboards` still polls `/tmp/dashboards` on disk (`updateIntervalSeconds: 30`). |

---

## 19. Security Considerations

- **Fail-closed production auth & rotation:** `backend/app/config.py` refuses to start in production mode without a strong `SHADOWCAST_API_TOKEN` (16+ chars, non-placeholder) and supports zero-downtime rotation via `SHADOWCAST_API_TOKEN_NEXT` or `SHADOWCAST_API_TOKENS`. See [docs/SECURITY.md](docs/SECURITY.md) and [docs/TESTING.md](docs/TESTING.md).
- **SSRF protection (`backend/app/security.py`):** Blocks `kubernetes.default*`, `localhost`, `metadata.google.internal`, loopback, link-local, and `169.254.169.254`, and validates `.svc.cluster.local`/`.svc` targets against the live cluster service list.
- **Hardened backend defaults:** `backend/app/main.py` enforces explicit `SHADOWCAST_CORS_ORIGINS` (no wildcard default), `backend/app/security.py` pins pre-flight HTTP probes to the validated IP with `verify=True` and `follow_redirects=False` (preventing DNS rebinding and redirect SSRF), and `TokenManager` persists SHA-256 revocation digests in production (`TOKEN_PERSISTENCE_REQUIRED=1`).
- **Network-restricted scrape endpoints:** `GET /api/v1/prometheus/targets` and `GET /metrics` are unauthenticated so Prometheus can scrape them; keep them restricted to internal cluster/host networks.
- **No tracked private keys / certificates:** Legacy dev certificates under `certs/` were removed from the Git index (see [docs/SECURITY.md](docs/SECURITY.md) for rotation and history-cleanup instructions). Generate fresh local mTLS certs outside the repo via `scripts/generate-dev-certs.sh`.
- **Optional xDS mTLS:** Operator ↔ Envoy gRPC supports mutual TLS (`--xds-tls-enabled=true`, `envoy.xdsTls.enabled=true`) with strict `serverAuth`/`clientAuth` EKU, SAN/SNI, and expiry checks and no plaintext fallback.
- **Header stripping:** Envoy routes strip `authorization` and `cookie` headers by default (`shadowcast.io/strip-auth`).
- **Least-privilege launcher cleanup:** `scripts/shadowcast-app.sh` tracks exact PIDs/process groups and refuses to terminate unrelated processes.

---

## 20. Contributing

1. Fork the repository and create a feature branch (`git checkout -b feature/<name>`).
2. Follow [AGENTS.md](AGENTS.md) rules if editing Kubebuilder types, markers, or controllers (run `make manifests generate` after changing `*_types.go`).
3. Verify changes before opening a Pull Request:
   ```bash
   go mod verify && go build ./...
   go test ./internal/controller/... ./internal/xds/... -count=1
   desktop-gtk/.venv/bin/pytest desktop-gtk/tests -v
   helm lint charts/shadowcast
   bash -n scripts/shadowcast-app.sh scripts/generate-demo-traffic.sh
   ```
   *(CI also runs `make lint-config && make lint` with the custom `logcheck` plugin and `make test-e2e` on Kind.)*
4. Use conventional commit messages (e.g., `feat:`, `fix:`, `docs:`). See [GIT_GUIDE.md](GIT_GUIDE.md) for the full ShadowCast branching, PR, conflict-resolution, and undo guide.

---

## 21. License & Author

- **Author / Maintainer:** [Neha874-ctrl](https://github.com/Neha874-ctrl)
- **Repository:** [github.com/Neha874-ctrl/ShadowCast](https://github.com/Neha874-ctrl/ShadowCast)
- **License:** **No standalone `LICENSE` file exists in the repository root yet.** Go source file headers generated by Kubebuilder declare `Copyright 2026.` and `Apache License, Version 2.0` (`hack/boilerplate.go.txt`). Add an official root-level `LICENSE` file specifying the exact copyright holder before distributing releases or inviting external contributions under Apache 2.0.

---

## 22. Future Improvements

The following items are **planned/suggested enhancements** (not yet implemented in the repository; see [PRD.md](PRD.md) for broader product context):

- Persistent database backend (e.g., PostgreSQL or SurrealDB) replacing `backend/data/sessions.json` for multi-replica HA deployments.
- Automated TLS certificate hot-reload / rotation (cert-manager + Envoy SDS / file watcher) without restarting the operator or Envoy.
- NetworkPolicies around control-plane `/metrics` and `/api/v1/prometheus/targets` in in-cluster deployments.
- Updating `Dockerfile` builder base image from `golang:1.23` (`GOTOOLCHAIN=auto`) to `golang:1.26`.
- Adding a standalone `LICENSE` file and real UI/Grafana screenshots to `docs/screenshots/`.
- Automated GitOps canary promotion (Argo Rollouts / Flux) and multi-protocol shadowing (gRPC, WebSockets).
