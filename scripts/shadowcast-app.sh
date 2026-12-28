#!/usr/bin/env bash
# ShadowCast Cockpit — Standalone Desktop Application Launcher & Service Lifecycle Manager
#
# Manages startup and safe, ownership-tracked shutdown of:
#   - Prometheus port-forward  (svc/prometheus-service  9090:9090)
#   - Envoy port-forward       (svc/envoy-service       10001:10001, 9901:9901)
#   - Grafana port-forward     (svc/grafana             3000:80)
#   - FastAPI control plane    (backend/.venv/bin/uvicorn app.main:app)
#   - ShadowCast Cockpit GTK4  (desktop-gtk/.venv/bin/shadowcast-gtk)
#
# Safety guarantees:
#   - Never kills pre-existing services or unrelated uvicorn/kubectl processes.
#   - Never stops or deletes Kubernetes pods, deployments, services, or clusters.
#   - Never logs or prints API tokens or credentials.

set -euo pipefail

# --- Configurable paths & defaults (no hardcoded username) ---
PROJECT_DIR="${SHADOWCAST_HOME:-$HOME/ShadowCast}"
STATE_DIR="${SHADOWCAST_STATE_DIR:-$HOME/.local/state/shadowcast}"
CONFIG_DIR="${SHADOWCAST_CONFIG_DIR:-$HOME/.config/shadowcast}"
CONFIG_FILE="$CONFIG_DIR/config.toml"

K8S_NAMESPACE="${SHADOWCAST_NAMESPACE:-default}"
PROM_SVC="${SHADOWCAST_PROM_SVC:-prometheus-service}"
PROM_LOCAL_PORT="${SHADOWCAST_PROM_PORT:-9090}"
PROM_REMOTE_PORT="${SHADOWCAST_PROM_REMOTE_PORT:-9090}"

ENVOY_SVC="${SHADOWCAST_ENVOY_SVC:-envoy-service}"
ENVOY_INGRESS_LOCAL_PORT="${SHADOWCAST_ENVOY_INGRESS_PORT:-10001}"
ENVOY_INGRESS_REMOTE_PORT="${SHADOWCAST_ENVOY_INGRESS_REMOTE_PORT:-10001}"
ENVOY_ADMIN_LOCAL_PORT="${SHADOWCAST_ENVOY_ADMIN_PORT:-9901}"
ENVOY_ADMIN_REMOTE_PORT="${SHADOWCAST_ENVOY_ADMIN_REMOTE_PORT:-9901}"

GRAFANA_SVC="${SHADOWCAST_GRAFANA_SVC:-grafana}"
GRAFANA_LOCAL_PORT="${SHADOWCAST_GRAFANA_PORT:-3000}"
GRAFANA_REMOTE_PORT="${SHADOWCAST_GRAFANA_REMOTE_PORT:-80}"

BACKEND_HOST="${SHADOWCAST_BACKEND_HOST:-127.0.0.1}"
BACKEND_UVICORN="$PROJECT_DIR/backend/.venv/bin/uvicorn"
GTK_BIN="$PROJECT_DIR/desktop-gtk/.venv/bin/shadowcast-gtk"

LOG_LAUNCHER="$STATE_DIR/launcher.log"
LOG_BACKEND="$STATE_DIR/backend.log"
LOG_PROM="$STATE_DIR/prometheus-pf.log"
LOG_ENVOY="$STATE_DIR/envoy-pf.log"
LOG_GRAFANA="$STATE_DIR/grafana-pf.log"
LOCK_FILE="$STATE_DIR/launcher.lock"

mkdir -p "$STATE_DIR"

# --- Process ownership tracking ---
declare -a CHILD_PIDS=()
declare -a CHILD_NAMES=()
CLEANED_UP=0

log() {
  local level="$1"; shift
  local line
  line="[$(date '+%Y-%m-%d %H:%M:%S')] [$level] $*"
  printf '%s\n' "$line" >> "$LOG_LAUNCHER"
  if [[ -t 2 ]]; then
    printf '%s\n' "$line" >&2
  fi
}

notify_error() {
  local msg="$1"
  log "ERROR" "$msg"
  if command -v zenity >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    zenity --error --title="ShadowCast Cockpit — Startup Error" --width=460 \
      --text="$msg\n\nLogs: $STATE_DIR" >/dev/null 2>&1 || true
  elif command -v notify-send >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    notify-send -u critical -a "ShadowCast Cockpit" "ShadowCast Startup Error" "$msg" >/dev/null 2>&1 || true
  fi
}

notify_info() {
  local msg="$1"
  log "INFO" "$msg"
  if command -v notify-send >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    notify-send -a "ShadowCast Cockpit" "ShadowCast Cockpit" "$msg" >/dev/null 2>&1 || true
  fi
}

fail() {
  notify_error "$1"
  exit 1
}

cleanup() {
  local exit_code=$?
  if (( CLEANED_UP == 1 )); then
    return "$exit_code"
  fi
  CLEANED_UP=1

  if (( ${#CHILD_PIDS[@]} > 0 )); then
    log "INFO" "Cleaning up ${#CHILD_PIDS[@]} launcher-owned process(es)..."
    # Terminate in reverse startup order (backend first, then port-forwards)
    local i pid name waited
    for (( i = ${#CHILD_PIDS[@]} - 1; i >= 0; i-- )); do
      pid="${CHILD_PIDS[$i]}"
      name="${CHILD_NAMES[$i]}"
      if kill -0 "$pid" 2>/dev/null; then
        log "INFO" "Stopping $name (pid=$pid)"
        kill -TERM "$pid" 2>/dev/null || true
      fi
    done

    for (( i = ${#CHILD_PIDS[@]} - 1; i >= 0; i-- )); do
      pid="${CHILD_PIDS[$i]}"
      name="${CHILD_NAMES[$i]}"
      waited=0
      while kill -0 "$pid" 2>/dev/null && (( waited < 50 )); do
        sleep 0.1
        waited=$(( waited + 1 ))
      done
      if kill -0 "$pid" 2>/dev/null; then
        log "WARN" "$name (pid=$pid) did not exit gracefully; sending SIGKILL"
        kill -KILL "$pid" 2>/dev/null || true
      fi
      wait "$pid" 2>/dev/null || true
      log "INFO" "Stopped $name (pid=$pid)"
    done
  else
    log "INFO" "No launcher-owned background processes to stop."
  fi

  log "INFO" "=== ShadowCast Cockpit session ended (exit=$exit_code) ==="
  return "$exit_code"
}

trap cleanup EXIT
trap 'log "INFO" "Received SIGINT"; exit 130' INT
trap 'log "INFO" "Received SIGTERM"; exit 143' TERM

# --- Single-instance launcher lock ---
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  notify_info "ShadowCast Cockpit is already running."
  exit 0
fi

log "INFO" "=== ShadowCast Cockpit session started ==="
log "INFO" "Project dir: $PROJECT_DIR | Namespace: $K8S_NAMESPACE"

# --- Pre-checks ---
[[ -x "$GTK_BIN" ]] || fail "GTK4 desktop executable not found at $GTK_BIN"
[[ -x "$BACKEND_UVICORN" ]] || fail "FastAPI uvicorn executable not found at $BACKEND_UVICORN"
command -v kubectl >/dev/null 2>&1 || fail "kubectl is not installed or not in PATH."
command -v curl >/dev/null 2>&1 || fail "curl is not installed or not in PATH."
command -v python3 >/dev/null 2>&1 || fail "python3 is not installed or not in PATH."

# --- Helpers ---
port_is_listening() {
  local port="$1"
  python3 - "$port" <<'PY'
import socket, sys
port = int(sys.argv[1])
for host, family in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            if s.connect_ex((host, port)) == 0:
                sys.exit(0)
    except OSError:
        continue
sys.exit(1)
PY
}

wait_for_http() {
  local name="$1"
  local url="$2"
  local timeout_sec="$3"
  local pid="${4:-}"
  local elapsed=0
  local max_steps=$(( timeout_sec * 5 ))
  while (( elapsed < max_steps )); do
    if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null; then
      return 1
    fi
    if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.2
    elapsed=$(( elapsed + 1 ))
  done
  return 1
}

register_child() {
  local name="$1"
  local pid="$2"
  CHILD_NAMES+=("$name")
  CHILD_PIDS+=("$pid")
  log "INFO" "Started $name (pid=$pid)"
}

check_deployment_ready() {
  local deploy="$1"
  local ready
  ready=$(kubectl get deployment "$deploy" -n "$K8S_NAMESPACE" \
    -o jsonpath='{.status.readyReplicas}' 2>/dev/null || echo "")
  if [[ -z "$ready" || "$ready" -lt 1 ]]; then
    fail "Kubernetes deployment '$deploy' in namespace '$K8S_NAMESPACE' is not ready (readyReplicas=${ready:-0})."
  fi
  log "INFO" "Deployment ready: $deploy (readyReplicas=$ready)"
}

start_port_forward_service() {
  local name="$1"
  local svc="$2"
  local check_port="$3"
  local check_url="$4"
  local log_file="$5"
  shift 5
  local mappings=("$@")

  # Check whether any target local port is already bound before spawning kubectl
  local all_free=1
  local m lp
  for m in "${mappings[@]}"; do
    lp="${m%%:*}"
    if port_is_listening "$lp"; then
      all_free=0
      break
    fi
  done

  if (( all_free == 0 )); then
    if curl -fsS --max-time 2 "$check_url" >/dev/null 2>&1; then
      log "INFO" "$name already healthy at $check_url — reusing existing process (will not stop on exit)."
      return 0
    fi
    fail "Port conflict for $name: local port already in use, but $check_url did not respond."
  fi

  printf '\n=== %s port-forward started at %s ===\n' "$name" "$(date '+%Y-%m-%d %H:%M:%S')" >> "$log_file"
  kubectl port-forward -n "$K8S_NAMESPACE" "svc/$svc" "${mappings[@]}" \
    >> "$log_file" 2>&1 &
  local pid=$!
  register_child "$name port-forward" "$pid"

  if ! wait_for_http "$name" "$check_url" 15 "$pid"; then
    fail "$name failed readiness check at $check_url. Check $log_file"
  fi
  log "INFO" "$name ready at $check_url"
}

# --- Read shared CLI/GTK4 config (never log api_token!) ---
[[ -f "$CONFIG_FILE" ]] || fail "Missing config at $CONFIG_FILE. Run: shadowcast login --server <URL> --token <TOKEN>"

read_cfg_val() {
  local key="$1"
  local default_val="${2:-}"
  python3 - "$CONFIG_FILE" "$key" "$default_val" <<'PY'
import sys, tomllib
from pathlib import Path
cfg = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
val = cfg.get(sys.argv[2], sys.argv[3])
print("" if val is None else str(val).strip())
PY
}

SERVER_URL="$(read_cfg_val server_url "http://127.0.0.1:8000")"
BACKEND_PORT="$(python3 - "$SERVER_URL" <<'PY'
import sys
from urllib.parse import urlparse
p = urlparse(sys.argv[1])
if p.port:
    print(p.port)
elif p.scheme == "https":
    print(443)
else:
    print(80)
PY
)"
BACKEND_HEALTH_URL="http://127.0.0.1:${BACKEND_PORT}/healthz"

# --- Step 1: Verify Kubernetes API & required workloads ---
log "INFO" "Checking Kubernetes cluster connectivity..."
if ! kubectl cluster-info >/dev/null 2>&1; then
  fail "Kubernetes cluster is unavailable. Start your cluster (e.g. Kind) and relaunch ShadowCast Cockpit."
fi

check_deployment_ready "prometheus-server"
check_deployment_ready "envoy-proxy"
check_deployment_ready "grafana"

# --- Step 2: Start required port-forwards (skip/reuse if already healthy) ---
start_port_forward_service "Prometheus" "$PROM_SVC" "$PROM_LOCAL_PORT" \
  "http://127.0.0.1:${PROM_LOCAL_PORT}/-/ready" "$LOG_PROM" \
  "${PROM_LOCAL_PORT}:${PROM_REMOTE_PORT}"

start_port_forward_service "Envoy" "$ENVOY_SVC" "$ENVOY_ADMIN_LOCAL_PORT" \
  "http://127.0.0.1:${ENVOY_ADMIN_LOCAL_PORT}/ready" "$LOG_ENVOY" \
  "${ENVOY_INGRESS_LOCAL_PORT}:${ENVOY_INGRESS_REMOTE_PORT}" \
  "${ENVOY_ADMIN_LOCAL_PORT}:${ENVOY_ADMIN_REMOTE_PORT}"

start_port_forward_service "Grafana" "$GRAFANA_SVC" "$GRAFANA_LOCAL_PORT" \
  "http://127.0.0.1:${GRAFANA_LOCAL_PORT}/api/health" "$LOG_GRAFANA" \
  "${GRAFANA_LOCAL_PORT}:${GRAFANA_REMOTE_PORT}"

# --- Step 3: Start FastAPI backend (reuse only if already healthy) ---
if port_is_listening "$BACKEND_PORT"; then
  if curl -fsS --max-time 2 "$BACKEND_HEALTH_URL" >/dev/null 2>&1; then
    log "INFO" "FastAPI backend already healthy at $BACKEND_HEALTH_URL — reusing existing process (will not stop on exit)."
  else
    fail "Port conflict on port $BACKEND_PORT: process is listening, but $BACKEND_HEALTH_URL did not respond."
  fi
else
  # Read token directly into process env; never echo or write to logs.
  api_token="$(read_cfg_val api_token "")"
  if [[ -z "$api_token" ]]; then
    fail "Missing api_token in $CONFIG_FILE. Run: shadowcast login --server <URL> --token <TOKEN>"
  fi

  printf '\n=== FastAPI backend started at %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_BACKEND"
  env \
    SHADOWCAST_API_TOKEN="$api_token" \
    SHADOWCAST_NAMESPACE="$K8S_NAMESPACE" \
    PROMETHEUS_URL="http://127.0.0.1:${PROM_LOCAL_PORT}" \
    GRAFANA_URL="http://127.0.0.1:${GRAFANA_LOCAL_PORT}" \
    "$BACKEND_UVICORN" app.main:app \
      --app-dir "$PROJECT_DIR/backend" \
      --host "$BACKEND_HOST" \
      --port "$BACKEND_PORT" \
      >> "$LOG_BACKEND" 2>&1 &
  backend_pid=$!
  unset api_token
  register_child "FastAPI backend" "$backend_pid"

  if ! wait_for_http "FastAPI backend" "$BACKEND_HEALTH_URL" 20 "$backend_pid"; then
    fail "FastAPI backend failed health check at $BACKEND_HEALTH_URL. Check $LOG_BACKEND"
  fi
  log "INFO" "FastAPI backend ready at $BACKEND_HEALTH_URL"
fi

# Verify backend health payload before presenting UI
if ! curl -fsS --max-time 3 "$BACKEND_HEALTH_URL" >/dev/null 2>&1; then
  fail "Backend health verification failed at $BACKEND_HEALTH_URL"
fi

# --- Step 4: Launch GTK4 Cockpit in foreground (trap runs on window close) ---
log "INFO" "Launching ShadowCast Cockpit GTK4 UI..."
"$GTK_BIN"
ui_exit=$?
log "INFO" "ShadowCast Cockpit GTK4 UI exited (code=$ui_exit)"
exit "$ui_exit"
