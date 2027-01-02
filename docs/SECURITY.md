# ShadowCast Security Assumptions & Hardening Guide

This document describes the security controls implemented in ShadowCast and the remaining assumptions/manual actions required for production deployments.

## 1. Authentication & Token Rotation

- **Mechanism:** Single-admin Bearer token authentication on all FastAPI management, validation, session, telemetry, and anomaly endpoints (`backend/app/security.py`).
- **Comparison:** Constant-time token comparison via `hmac.compare_digest`.
- **Fail-closed startup:** When `SHADOWCAST_DEV_MODE` is not enabled (the default `SHADOWCAST_ENV=production`), FastAPI **refuses to start** if:
  - `SHADOWCAST_API_TOKEN` / `SHADOWCAST_API_TOKENS` is missing or empty,
  - the token equals the legacy placeholder `sc-dev-token-change-in-prod`, or
  - any configured token is shorter than 16 characters.
- **Zero-downtime token rotation:**
  1. Generate a new token: `openssl rand -hex 32`.
  2. Set `SHADOWCAST_API_TOKEN_NEXT=<new-token>` alongside the existing `SHADOWCAST_API_TOKEN` (or supply a comma-separated `SHADOWCAST_API_TOKENS`).
  3. Restart FastAPI and update clients (`~/.config/shadowcast/config.toml`).
  4. Promote the new token to `SHADOWCAST_API_TOKEN` and unset `SHADOWCAST_API_TOKEN_NEXT`.
- **Known limitation:** The backend currently models **one administrative identity** (`admin-token`). Multi-user RBAC, OIDC/SSO, and per-workspace tenant isolation are not implemented.

## 2. Public vs. Protected Endpoints

- Unauthenticated infrastructure endpoints:
  - `GET /healthz`
  - `GET /metrics`
  - `GET /api/v1/prometheus/targets` (contains **no** tokens or credentials)
- Restrict network access to `/metrics` and `/api/v1/prometheus/targets` using firewall rules, private binds, or Kubernetes `NetworkPolicy` resources.

## 3. Kubernetes RBAC & Network Policies

- Operator ClusterRole (`config/rbac/role.yaml`, auto-generated via `make manifests`) grants least-privilege verbs strictly on `traffic.shadowcast.io/shadowpolicies`, `shadowpolicies/status`, and `shadowpolicies/finalizers`.
- Helm chart `charts/shadowcast/templates/networkpolicy.yaml` (enabled via `security.enableNetworkPolicies: true`) restricts:
  - Envoy admin port (`:9901`) strictly to pods matching `app: prometheus`.
  - Diferencia proxy port (`:8080`) strictly to pods matching `app: envoy`.
  - Diferencia metrics port (`:8060`) strictly to pods matching `app: prometheus`.
- **Important:** Do **not** expose Envoy's admin interface (`:9901`) via Ingress, NodePort, or LoadBalancer.

## 4. SSRF & TLS Hardening

- `validate_url_ssrf()` enforces:
  - Only `http://` and `https://` schemes; embedded credentials (`user:pass@host`) rejected.
  - Restricted hosts rejected (`localhost`, `kubernetes.default.svc*`, `metadata.google.internal`, `metadata.azure.internal`, etc.).
  - Direct IP literals (including IPv4-mapped IPv6 like `::ffff:169.254.169.254`) checked before DNS lookup.
  - **All** resolved IPv4/IPv6 addresses from `socket.getaddrinfo` validated against metadata, loopback, link-local, unspecified, multicast, reserved, and private RFC 1918 / RFC 4193 ranges.
  - Private CIDRs are blocked by default unless explicitly listed in `SHADOWCAST_ALLOW_PRIVATE_CIDRS`.
  - Verified Kubernetes cluster services (`*.svc.cluster.local` / `*.svc`) remain supported when present in the live cluster service list (except `kubernetes.default.*`).
- Preflight HTTP checks default to `verify=True` (`SHADOWCAST_PREFLIGHT_VERIFY_TLS=true`) and `follow_redirects=False`.

## 5. Header Handling & Side-Effect Safety

- Dynamic Envoy xDS routes strip `authorization` and `cookie` headers by default (`shadowcast.io/strip-auth` annotation; set `"false"` only when explicitly required).
- Diferencia enforces an explicit allowlist of non-sensitive request headers plus a hard security denylist (`authorization`, `proxy-authorization`, `cookie`, `set-cookie`, `x-api-key`, `x-auth-token`, hop-by-hop headers) and injects `X-Shadow-Mode: true` on candidate requests.
- **Write-operation risk:** Mirroring `POST`, `PUT`, `PATCH`, or `DELETE` requests to a candidate sharing production databases or external APIs can duplicate real-world side effects. Use `EXCLUDED_SHADOW_METHODS=POST,PUT,PATCH,DELETE` (or Helm `diferencia.excludedWriteMethods`) for read-only shadowing.

## 6. Secrets, Certificates & Audit Logging

- Structured JSON audit logs are emitted by `backend/app/audit.py` (`shadowcast.audit`) for startup validation, auth failures, SSRF blocks, session mutations, and circuit-breaker trips. Sensitive keys (`token`, `authorization`, `password`, `secret`, `cookie`, `api_key`, `credential`) are automatically redacted.
- `.gitignore` excludes `*.key`, `*.pem`, `*.p12`, `*.pfx`, `*.jks`, `.env`, `.env.*`, `certs/*.key`, `certs/*.crt`, `certs/*.srl`, `certs/*.csr`, and `token_state.json`.
- **Remediation of previously committed keys (`certs/ca.key`, `certs/server.key`):**
  - Both files have been removed from the Git index with `git rm --cached` (local dev files remain intact on disk) and CI (`.github/workflows/security.yml`) now **fails** if any private key or ephemeral cert artifact is tracked.
  - Generate fresh local dev certificates with `./scripts/generate-dev-certs.sh [output-dir]` (default: `~/.local/share/shadowcast/certs`, mode `0600` on keys).
  - **Treat the previously committed CA and server keys as compromised.** Rotation & history-cleanup checklist (coordinate with all collaborators before force-pushing):
    1. Generate a brand-new CA and server/client certificates with `./scripts/generate-dev-certs.sh /secure/path` (or your organization's PKI / cert-manager).
    2. Replace TLS Secrets for every dependent component: xDS gRPC server (`--xds-tls-cert`, `--xds-tls-key`, `--xds-tls-ca`), Envoy client Secret (`shadowcast-xds-client-tls`), and any external client trusting the old CA.
    3. Remove old keys from Git history on a fresh clone using `git-filter-repo`:
       ```bash
       git filter-repo --invert-paths --path certs/ca.key --path certs/server.key --path certs/ca.srl --path certs/server.csr
       git push --force-with-lease --all
       git push --force-with-lease --tags
       ```
    4. Have all collaborators re-clone or reset onto the rewritten branches.
    5. Verify zero hits with `gitleaks detect --source . --redact` before closing the incident.
- Example Kubernetes Secret for the FastAPI control plane:
  ```bash
  kubectl create secret generic shadowcast-api-auth \
    --from-literal=api-token="$(openssl rand -hex 32)"
  ```
- CI secret scanning runs via `.github/workflows/security.yml` (Gitleaks + private key / hardcoded token checks).
