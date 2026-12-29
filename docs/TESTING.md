# ShadowCast Testing Guide

All automated suites below run in isolated environments and do **not** modify or destroy existing Kind clusters or workloads.

## 1. Go Unit & Controller Tests (with Race Detector)

```bash
gofmt -l ./api ./cmd ./internal ./test/integration
go vet ./...
go test -race -v ./internal/...
go build ./...
```

What is covered:
- `internal/xds`: single/multi-policy snapshot generation, dynamic mirror percentage progression (`5% → 10% → 25% → 50% → 100% → 0%`), `ignoredFields`/target version hashing, policy spec validation, Envoy `/config_dump` verification (match and drift detection), and xDS stream connect/NACK/reconnect tracking.
- `internal/controller`: envtest-backed reconciliation covering create, dynamic update with mock Envoy `/config_dump` sync verification (`EnvoySynced=False` + requeue when stale, `True` when synced), and multi-policy deletion isolation.

## 2. Isolated End-to-End xDS Pipeline Integration Test

```bash
make test-integration
```

Runs `test/integration/pipeline_test.go` against real `envtest` (Kubernetes API server + etcd), a real gRPC xDS ADS v3 server, the `ShadowPolicyReconciler`, and lightweight configurable HTTP primary/shadow services. Covers Tests 1–8:
1. Policy creation & status conditions
2. Real xDS ADS v3 propagation
3. Traffic mirroring & primary response isolation
4. Dynamic mirror percentage updates (`25% → 50% → 100%`)
5. Differential analysis (baseline match vs payload mismatch)
6. Shadow `503` failure protection & zero-mirror circuit breaker
7. Recovery & safe resume (`50%`)
8. Policy deletion preserving unrelated concurrent policies

## 3. Diferencia Differential Comparison Tests

```bash
pytest diferencia/tests/test_diferencia.py -v
```

Requires `flask`, `requests`, `prometheus-client`, and `pytest`. Tests all 7 HTTP methods (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`), header allowlisting/stripping, `ignoredFields` deep JSON comparison, every difference classification (`IDENTICAL`, `STATUS_MISMATCH`, `MISSING_FIELD`, `EXTRA_FIELD`, `BODY_MISMATCH`, `HEADER_MISMATCH`, `LATENCY_REGRESSION`, `REQUEST_FAILURE`), write-method safety exclusions, and `/compare` + `/comparisons`.

## 4. FastAPI Security & Control-Plane API Tests

```bash
backend/.venv/bin/pytest backend/tests/test_security_and_api.py -v
```

Covers fail-closed production token validation, constant-time token auth & zero-downtime rotation, audit-log redaction, SSRF blocking (schemes, embedded creds, loopback, metadata, IPv4-mapped IPv6, RFC 1918, multi-record DNS), verified K8s cluster service allowlisting, and session lifecycle + Prometheus HTTP SD.

## 5. GTK4 Cockpit Tests

```bash
desktop-gtk/.venv/bin/pytest desktop-gtk/tests -v
```

## 6. Helm Chart & Shell Script Validation

```bash
helm lint charts/shadowcast
helm template shadowcast charts/shadowcast --set envoy.mode=xds > /dev/null
helm template shadowcast charts/shadowcast --set envoy.mode=static > /dev/null
bash -n scripts/*.sh
```

## 7. Full Kind Cluster E2E (Optional, Separate Cluster)

`make test-e2e` creates and tears down an isolated Kind cluster named `shadowcast-test-e2e` (never touching an existing `shadowcast` cluster). Only run it when you want a full Kind container E2E pass.
