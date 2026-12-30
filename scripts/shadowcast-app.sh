#!/usr/bin/env bash
# ShadowCast Cockpit — Complete One-Click Desktop Stack Launcher & Lifecycle Manager
#
# Automatically starts (if not already healthy) and cleanly stops (only processes
# owned by this launcher):
#   1. FastAPI Control Plane    (uvicorn app.main:app --host 0.0.0.0 --port 8000)
#   2. Go Kubernetes Operator   (go run ./cmd/main.go --metrics-bind-address=:8082 --metrics-secure=false)
#   3. Kubernetes port-forwards (Prometheus :9090, Envoy :10001/:9901, Grafana :3000->80)
#   4. ShadowCast Cockpit GTK4  (desktop-gtk/.venv/bin/shadowcast-gtk)
#
# Traffic generation is intentionally NOT started automatically.
#
# Safety guarantees:
#   - Uses process groups (setsid) so stopping `go run` also stops its compiled child.
#   - Never uses blind `pkill -f "go-build/.*/main"` or kills unrelated processes.
#   - Never stops pre-existing services that were already running before launch.
#   - Never stops or deletes Kubernetes pods, deployments, services, or clusters.
#   - Never logs or prints API tokens or credentials.

set -euo pipefail

# --- Configurable paths & defaults (resolved dynamically from script location) ---
SCRIPT_REAL_PATH="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_REAL_PATH")" && pwd)"
PROJECT_DIR="${SHADOWCAST_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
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

BACKEND_HOST="${SHADOWCAST_BACKEND_HOST:-0.0.0.0}"
OPERATOR_PROBE_PORT="${SHADOWCAST_OPERATOR_PROBE_PORT:-8081}"
OPERATOR_METRICS_PORT="${SHADOWCAST_OPERATOR_METRICS_PORT:-8082}"

BACKEND_UVICORN="$PROJECT_DIR/backend/.venv/bin/uvicorn"
GTK_BIN="${SHADOWCAST_GTK_CMD:-$PROJECT_DIR/desktop-gtk/.venv/bin/shadowcast-gtk}"

LOG_LAUNCHER="${SHADOWCAST_LAUNCHER_LOG:-$STATE_DIR/launcher.log}"
LOG_BACKEND="${SHADOWCAST_BACKEND_LOG:-/tmp/shadowcast-backend.log}"
LOG_OPERATOR="${SHADOWCAST_OPERATOR_LOG:-/tmp/shadowcast-operator.log}"
LOG_PROM="$STATE_DIR/prometheus-pf.log"
LOG_ENVOY="${SHADOWCAST_ENVOY_LOG:-/tmp/shadowcast-envoy-port-forward.log}"
LOG_GRAFANA="$STATE_DIR/grafana-pf.log"
LOCK_FILE="$STATE_DIR/launcher.lock"
ENVOY_PF_PID_FILE="$STATE_DIR/envoy-pf.pid"

HEALTH_TIMEOUT_SEC="${SHADOWCAST_HEALTH_TIMEOUT:-20}"
ENVOY_MONITOR_INTERVAL_SEC="${SHADOWCAST_ENVOY_MONITOR_INTERVAL:-10}"

mkdir -p "$STATE_DIR"

# --- Explicit PID & ownership tracking ---
BACKEND_PID=""
OPERATOR_PID=""
PROM_PF_PID=""
ENVOY_PF_PID=""
GRAFANA_PF_PID=""
ENVOY_MONITOR_PID=""

declare -a OWNED_PIDS=()
declare -a OWNED_NAMES=()
declare -a OWNED_PGROUPS=() # "1" if started with setsid (kill -$pid), else "0"
CLEANED_UP=0

log() {
  local level="$1"; shift
  local msg="[ShadowCast] $*"
  local file_line="[$(date '+%Y-%m-%d %H:%M:%S')] [$level] $msg"
  printf '%s\n' "$file_line" >> "$LOG_LAUNCHER"
  if [[ -t 2 ]]; then
    printf '%s\n' "$msg" >&2
  fi
}

notify_error() {
  local msg="$1"
  log "ERROR" "$msg"
  if [[ "${SHADOWCAST_NO_DIALOG:-0}" != "1" ]]; then
    if command -v zenity >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
      zenity --error --title="ShadowCast Cockpit — Startup Error" --width=500 \
        --text="$msg\n\nLogs:\n• $LOG_LAUNCHER\n• $LOG_BACKEND\n• $LOG_OPERATOR" >/dev/null 2>&1 || true
    elif command -v notify-send >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
      notify-send -u critical -a "ShadowCast Cockpit" "ShadowCast Startup Error" "$msg" >/dev/null 2>&1 || true
    fi
  fi
}

notify_info() {
  local msg="$1"
  log "INFO" "$msg"
  if [[ "${SHADOWCAST_NO_DIALOG:-0}" != "1" ]] && command -v notify-send >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    notify-send -a "ShadowCast Cockpit" "ShadowCast Cockpit" "$msg" >/dev/null 2>&1 || true
  fi
}

fail() {
  notify_error "$1"
  exit 1
}

register_owned() {
  local name="$1"
  local pid="$2"
  local is_pgroup="${3:-0}"
  OWNED_NAMES+=("$name")
  OWNED_PIDS+=("$pid")
  OWNED_PGROUPS+=("$is_pgroup")
  log "INFO" "Started $name (pid=$pid, pgroup=$is_pgroup)"
}

stop_owned_target() {
  local pid="$1"
  local is_pgroup="$2"
  local sig="$3"
  if [[ "$is_pgroup" == "1" ]]; then
    kill "-$sig" -- "-$pid" 2>/dev/null || kill "-$sig" "$pid" 2>/dev/null || true
  else
    kill "-$sig" "$pid" 2>/dev/null || true
  fi
}

target_alive() {
  local pid="$1"
  local is_pgroup="$2"
  if [[ "$is_pgroup" == "1" ]]; then
    kill -0 -- "-$pid" 2>/dev/null || kill -0 "$pid" 2>/dev/null
  else
    kill -0 "$pid" 2>/dev/null
  fi
}

cleanup() {
  local exit_code=$?
  if (( CLEANED_UP == 1 )); then
    return "$exit_code"
  fi
  CLEANED_UP=1

  # Stop Envoy health monitor first so it cannot respawn a tunnel during shutdown
  if [[ -n "${ENVOY_MONITOR_PID:-}" ]] && kill -0 "$ENVOY_MONITOR_PID" 2>/dev/null; then
    log "INFO" "Stopping Envoy health monitor (pid=$ENVOY_MONITOR_PID)"
    kill -TERM "$ENVOY_MONITOR_PID" 2>/dev/null || true
    local mwaited=0
    while kill -0 "$ENVOY_MONITOR_PID" 2>/dev/null && (( mwaited < 30 )); do
      sleep 0.1
      mwaited=$(( mwaited + 1 ))
    done
    if kill -0 "$ENVOY_MONITOR_PID" 2>/dev/null; then
      kill -KILL "$ENVOY_MONITOR_PID" 2>/dev/null || true
    fi
    wait "$ENVOY_MONITOR_PID" 2>/dev/null || true
    log "INFO" "Stopped Envoy health monitor (pid=$ENVOY_MONITOR_PID)"
  fi

  # Include the latest launcher-owned Envoy PF PID recorded by the monitor
  if [[ -f "$ENVOY_PF_PID_FILE" ]]; then
    local latest_envoy_pid
    latest_envoy_pid="$(tr -d '[:space:]' < "$ENVOY_PF_PID_FILE" 2>/dev/null || echo "")"
    if [[ "$latest_envoy_pid" =~ ^[0-9]+$ ]]; then
      local already_tracked=0 existing_pid
      for existing_pid in "${OWNED_PIDS[@]:-}"; do
        if [[ "$existing_pid" == "$latest_envoy_pid" ]]; then
          already_tracked=1
          break
        fi
      done
      if (( already_tracked == 0 )); then
        OWNED_NAMES+=("Envoy port-forward")
        OWNED_PIDS+=("$latest_envoy_pid")
        OWNED_PGROUPS+=("0")
      fi
    fi
    rm -f "$ENVOY_PF_PID_FILE"
  fi

  if (( ${#OWNED_PIDS[@]} > 0 )); then
    log "INFO" "Stopping ${#OWNED_PIDS[@]} launcher-owned process(es)..."
    local i pid name is_pgroup waited

    for (( i = ${#OWNED_PIDS[@]} - 1; i >= 0; i-- )); do
      pid="${OWNED_PIDS[$i]}"
      name="${OWNED_NAMES[$i]}"
      is_pgroup="${OWNED_PGROUPS[$i]}"
      if target_alive "$pid" "$is_pgroup"; then
        log "INFO" "Stopping $name (pid=$pid)"
        stop_owned_target "$pid" "$is_pgroup" "TERM"
      fi
    done

    for (( i = ${#OWNED_PIDS[@]} - 1; i >= 0; i-- )); do
      pid="${OWNED_PIDS[$i]}"
      name="${OWNED_NAMES[$i]}"
      is_pgroup="${OWNED_PGROUPS[$i]}"
      waited=0
      while target_alive "$pid" "$is_pgroup" && (( waited < 50 )); do
        sleep 0.1
        waited=$(( waited + 1 ))
      done
      if target_alive "$pid" "$is_pgroup"; then
        log "WARN" "$name (pid=$pid) did not exit gracefully; sending SIGKILL"
        stop_owned_target "$pid" "$is_pgroup" "KILL"
      fi
      wait "$pid" 2>/dev/null || true
      log "INFO" "Stopped $name (pid=$pid)"
    done
  else
    log "INFO" "No launcher-owned background processes to stop."
  fi

  log "INFO" "ShadowCast Cockpit session ended (exit=$exit_code)."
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

log "INFO" "=== ShadowCast Cockpit stack startup ==="
log "INFO" "Project dir: $PROJECT_DIR | Namespace: $K8S_NAMESPACE"

# --- Pre-checks ---
[[ -d "$PROJECT_DIR" ]] || fail "Project directory not found at $PROJECT_DIR"
[[ -x "$GTK_BIN" ]] || fail "GTK4 desktop executable not found at $GTK_BIN"
[[ -x "$BACKEND_UVICORN" ]] || fail "FastAPI uvicorn executable not found at $BACKEND_UVICORN"
command -v kubectl >/dev/null 2>&1 || fail "kubectl is not installed or not in PATH."
command -v curl >/dev/null 2>&1 || fail "curl is not installed or not in PATH."
command -v python3 >/dev/null 2>&1 || fail "python3 is not installed or not in PATH."
command -v go >/dev/null 2>&1 || fail "go is not installed or not in PATH."
command -v ss >/dev/null 2>&1 || fail "ss (iproute2) is not installed or not in PATH."

# --- Helpers ---
port_is_listening() {
  local port="$1"
  ss -tlnH | awk '{print $4}' | grep -qE "[:.]${port}$"
}

# Print "pid cmdline" for the process listening on *port* (if visible via ss -tlnp)
describe_port_owner() {
  local port="$1"
  local line pid cmd
  line=$(ss -tlnpH 2>/dev/null | awk -v p=":$port" '$4 ~ p"$" {print; exit}')
  if [[ -z "$line" ]]; then
    echo "unknown"
    return
  fi
  pid=$(printf '%s' "$line" | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | head -n 1)
  if [[ -z "$pid" ]]; then
    echo "unknown (insufficient permissions)"
    return
  fi
  cmd=$(ps -o args= -p "$pid" 2>/dev/null | tr '\n' ' ' | sed 's/[[:space:]]*$//' || echo "unknown")
  echo "pid=$pid cmd=$cmd"
}

# Extract PID listening on *port*, or empty string if unavailable
get_port_pid() {
  local port="$1"
  local line
  line=$(ss -tlnpH 2>/dev/null | awk -v p=":$port" '$4 ~ p"$" {print; exit}')
  printf '%s' "$line" | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | head -n 1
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
    if curl -sf --max-time 2 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.2
    elapsed=$(( elapsed + 1 ))
  done
  return 1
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

start_port_forward() {
  local name="$1"
  local svc="$2"
  local check_url="$3"
  local log_file="$4"
  local pid_var="$5"
  shift 5
  local mappings=("$@")

  local all_free=1 m lp
  for m in "${mappings[@]}"; do
    lp="${m%%:*}"
    if port_is_listening "$lp"; then
      all_free=0
      break
    fi
  done

  if (( all_free == 0 )); then
    if curl -sf --max-time 2 "$check_url" >/dev/null 2>&1; then
      log "INFO" "$name is already healthy at $check_url (reusing external process; will not stop on exit)."
      return 0
    fi
    local conflict_info=""
    for m in "${mappings[@]}"; do
      lp="${m%%:*}"
      if port_is_listening "$lp"; then
        conflict_info+=" port $lp owned by $(describe_port_owner "$lp");"
      fi
    done
    fail "Port conflict for $name:${conflict_info} $check_url is not healthy."
  fi

  log "INFO" "Starting $name port-forward (svc/$svc ${mappings[*]})..."
  printf '\n=== %s port-forward started at %s ===\n' "$name" "$(date '+%Y-%m-%d %H:%M:%S')" >> "$log_file"
  kubectl port-forward -n "$K8S_NAMESPACE" "svc/$svc" "${mappings[@]}" \
    >> "$log_file" 2>&1 &
  local pid=$!
  printf -v "$pid_var" '%s' "$pid"
  register_owned "$name port-forward" "$pid" 0
}

is_verified_shadowcast_operator_pid() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  local args
  args=$(ps -o args= -p "$pid" 2>/dev/null || echo "")
  [[ -n "$args" ]] || return 1
  # Explicit ShadowCast operator signatures only (never generic go-build match)
  [[ "$args" == *"shadowcast-manager"* || "$args" == *"shadowcast-operator"* || "$args" == *"cmd/main.go"* || "$args" == *"shadowcast-controller"* ]]
}

is_verified_envoy_pf_pid() {
  local pid="$1"
  [[ -n "$pid" ]] || return 1
  local args
  args=$(ps -o args= -p "$pid" 2>/dev/null || echo "")
  [[ -n "$args" ]] || return 1
  # Strict match: kubectl port-forward targeting svc/envoy-service (or envoy-service)
  [[ "$args" == *"kubectl"* && "$args" == *"port-forward"* && "$args" == *"$ENVOY_SVC"* ]]
}

is_envoy_ready() {
  local body
  body=$(curl -sf --max-time 2 "$ENVOY_READY_URL" 2>/dev/null | tr -d '[:space:]' || echo "")
  [[ "$body" == "LIVE" ]]
}

is_envoy_traffic_reachable() {
  local code
  code=$(curl -sS -o /dev/null -w "%{http_code}" --max-time 3 "$ENVOY_TRAFFIC_URL" 2>/dev/null || echo "000")
  [[ "$code" =~ ^[1-5][0-9][0-9]$ ]]
}

stop_pid_gracefully() {
  local pid="$1"
  local label="$2"
  [[ -n "$pid" ]] || return 0
  if ! kill -0 "$pid" 2>/dev/null; then
    return 0
  fi
  log "INFO" "Stopping $label (pid=$pid)"
  kill -TERM "$pid" 2>/dev/null || true
  local waited=0
  while kill -0 "$pid" 2>/dev/null && (( waited < 30 )); do
    sleep 0.1
    waited=$(( waited + 1 ))
  done
  if kill -0 "$pid" 2>/dev/null; then
    log "WARN" "$label (pid=$pid) did not exit gracefully; sending SIGKILL"
    kill -KILL "$pid" 2>/dev/null || true
    sleep 0.2
  fi
  wait "$pid" 2>/dev/null || true
}

wait_for_ports_free() {
  local timeout_sec="$1"
  shift
  local ports=("$@")
  local elapsed=0 max_steps=$(( timeout_sec * 5 ))
  while (( elapsed < max_steps )); do
    local busy=0 p
    for p in "${ports[@]}"; do
      if port_is_listening "$p"; then
        busy=1
        break
      fi
    done
    if (( busy == 0 )); then
      return 0
    fi
    sleep 0.2
    elapsed=$(( elapsed + 1 ))
  done
  return 1
}

wait_for_envoy_live() {
  local timeout_sec="$1"
  local pid="${2:-}"
  local elapsed=0 max_steps=$(( timeout_sec * 5 ))
  while (( elapsed < max_steps )); do
    if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null; then
      return 1
    fi
    if is_envoy_ready; then
      return 0
    fi
    sleep 0.2
    elapsed=$(( elapsed + 1 ))
  done
  return 1
}

ensure_envoy_port_forward() {
  local mode="${1:-startup}" # "startup" or "recover"

  log "INFO" "Checking Envoy port-forward..."
  if is_envoy_ready; then
    if [[ "$mode" == "startup" ]]; then
      if is_envoy_traffic_reachable; then
        log "INFO" "Envoy tunnel is healthy."
        return 0
      fi
      log "WARN" "Envoy /ready returned LIVE, but traffic endpoint $ENVOY_TRAFFIC_URL is unreachable."
    else
      log "INFO" "Envoy tunnel is healthy."
      return 0
    fi
  fi

  log "WARN" "Envoy readiness check failed."

  # Stop our previously tracked Envoy port-forward if still alive
  local tracked_pid=""
  if [[ -f "$ENVOY_PF_PID_FILE" ]]; then
    tracked_pid="$(tr -d '[:space:]' < "$ENVOY_PF_PID_FILE" 2>/dev/null || echo "")"
  fi
  if [[ -z "$tracked_pid" && -n "${ENVOY_PF_PID:-}" ]]; then
    tracked_pid="$ENVOY_PF_PID"
  fi
  if [[ "$tracked_pid" =~ ^[0-9]+$ ]] && kill -0 "$tracked_pid" 2>/dev/null; then
    log "WARN" "Stale Envoy port-forward detected (pid=$tracked_pid)."
    stop_pid_gracefully "$tracked_pid" "stale Envoy port-forward"
    rm -f "$ENVOY_PF_PID_FILE"
    ENVOY_PF_PID=""
  fi

  # Inspect local Envoy ports safely (never terminate unrelated processes)
  local chk_port owner_pid owner_desc
  for chk_port in "$ENVOY_INGRESS_LOCAL_PORT" "$ENVOY_ADMIN_LOCAL_PORT"; do
    if port_is_listening "$chk_port"; then
      owner_pid="$(get_port_pid "$chk_port")"
      owner_desc="$(describe_port_owner "$chk_port")"
      if is_verified_envoy_pf_pid "$owner_pid"; then
        log "WARN" "Stale Envoy port-forward detected on port $chk_port ($owner_desc)."
        stop_pid_gracefully "$owner_pid" "stale Envoy port-forward"
      else
        log "ERROR" "Port conflict on port $chk_port owned by unrelated process ($owner_desc). Refusing to terminate."
        return 1
      fi
    fi
  done

  if ! wait_for_ports_free 5 "$ENVOY_INGRESS_LOCAL_PORT" "$ENVOY_ADMIN_LOCAL_PORT"; then
    log "ERROR" "Envoy local ports $ENVOY_INGRESS_LOCAL_PORT/$ENVOY_ADMIN_LOCAL_PORT did not become free."
    return 1
  fi

  log "INFO" "Restarting Envoy port-forward..."
  printf '\n=== Envoy port-forward started at %s (mode=%s) ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$mode" >> "$LOG_ENVOY"
  kubectl port-forward -n "$K8S_NAMESPACE" "svc/$ENVOY_SVC" \
    "${ENVOY_INGRESS_LOCAL_PORT}:${ENVOY_INGRESS_REMOTE_PORT}" \
    "${ENVOY_ADMIN_LOCAL_PORT}:${ENVOY_ADMIN_REMOTE_PORT}" \
    >> "$LOG_ENVOY" 2>&1 &
  local new_pid=$!
  ENVOY_PF_PID="$new_pid"
  printf '%s\n' "$new_pid" > "$ENVOY_PF_PID_FILE"
  if [[ "$mode" == "startup" ]]; then
    register_owned "Envoy port-forward" "$new_pid" 0
  else
    log "INFO" "Started recovered Envoy port-forward (pid=$new_pid)"
  fi

  log "INFO" "Waiting for Envoy readiness..."
  if ! wait_for_envoy_live "$HEALTH_TIMEOUT_SEC" "$new_pid"; then
    log "ERROR" "Envoy failed readiness check at $ENVOY_READY_URL. Check $LOG_ENVOY"
    return 1
  fi

  if ! is_envoy_traffic_reachable; then
    log "ERROR" "Envoy /ready is LIVE, but traffic endpoint $ENVOY_TRAFFIC_URL is unreachable. Check $LOG_ENVOY"
    return 1
  fi

  log "INFO" "Envoy is LIVE. Port-forward recovered successfully."
  return 0
}

start_envoy_monitor() {
  (
    local stop_monitor=0
    trap 'stop_monitor=1' TERM INT
    while (( stop_monitor == 0 )); do
      # Sleep in 1s slices so SIGTERM stops the monitor promptly
      local s=0
      while (( s < ENVOY_MONITOR_INTERVAL_SEC && stop_monitor == 0 )); do
        sleep 1
        s=$(( s + 1 ))
      done
      (( stop_monitor == 0 )) || break

      if ! is_envoy_ready; then
        log "WARN" "Envoy readiness check failed during continuous monitoring."
        if ensure_envoy_port_forward "recover"; then
          log "INFO" "Continuing Envoy health monitoring."
        else
          log "WARN" "Envoy recovery attempt failed; will retry in ${ENVOY_MONITOR_INTERVAL_SEC}s."
        fi
      fi
    done
  ) &
  ENVOY_MONITOR_PID=$!
  log "INFO" "Started Envoy health monitor (pid=$ENVOY_MONITOR_PID, interval=${ENVOY_MONITOR_INTERVAL_SEC}s)"
}

# --- Read shared CLI/GTK4 config (never log api_token!) ---
[[ -f "$CONFIG_FILE" ]] || fail "Missing config at $CONFIG_FILE. Run: shadowcast login --server <URL> --token <TOKEN>"

SERVER_URL="$(read_cfg_val server_url "http://localhost:8000")"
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
BACKEND_METRICS_URL="http://127.0.0.1:${BACKEND_PORT}/metrics"
OPERATOR_PROBE_URL="http://127.0.0.1:${OPERATOR_PROBE_PORT}/healthz"
OPERATOR_METRICS_URL="http://127.0.0.1:${OPERATOR_METRICS_PORT}/metrics"
PROM_READY_URL="http://127.0.0.1:${PROM_LOCAL_PORT}/-/ready"
ENVOY_READY_URL="http://127.0.0.1:${ENVOY_ADMIN_LOCAL_PORT}/ready"
ENVOY_TRAFFIC_URL="http://127.0.0.1:${ENVOY_INGRESS_LOCAL_PORT}/"
GRAFANA_HEALTH_URL="http://127.0.0.1:${GRAFANA_LOCAL_PORT}/api/health"

# --- Step 1: Verify Kubernetes API & required workloads ---
log "INFO" "Checking Kubernetes cluster connectivity..."
if ! kubectl cluster-info >/dev/null 2>&1; then
  fail "Kubernetes cluster is unavailable. Start your cluster (e.g. Kind) and relaunch ShadowCast Cockpit."
fi

check_deployment_ready "prometheus-server"
check_deployment_ready "envoy-proxy"
check_deployment_ready "grafana"

# --- Step 2: Check existing services & start FastAPI Control Plane ---
if port_is_listening "$BACKEND_PORT"; then
  if curl -sf --max-time 2 "$BACKEND_METRICS_URL" 2>/dev/null | grep -q "shadowcast_session_state"; then
    log "INFO" "FastAPI Control Plane already healthy on port $BACKEND_PORT (reusing external process; will not stop on exit)."
  else
    fail "Port conflict on port $BACKEND_PORT ($(describe_port_owner "$BACKEND_PORT")): endpoint $BACKEND_METRICS_URL did not return ShadowCast metrics."
  fi
else
  api_token="$(read_cfg_val api_token "")"
  if [[ -z "$api_token" ]]; then
    fail "Missing api_token in $CONFIG_FILE. Run: shadowcast login --server <URL> --token <TOKEN>"
  fi

  log "INFO" "Starting FastAPI Control Plane..."
  printf '\n=== FastAPI Control Plane started at %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_BACKEND"
  (
    cd "$PROJECT_DIR/backend"
    exec env \
      SHADOWCAST_API_TOKEN="$api_token" \
      SHADOWCAST_NAMESPACE="$K8S_NAMESPACE" \
      PROMETHEUS_URL="http://127.0.0.1:${PROM_LOCAL_PORT}" \
      GRAFANA_URL="http://localhost:${GRAFANA_LOCAL_PORT}" \
      "$BACKEND_UVICORN" app.main:app \
        --host "$BACKEND_HOST" \
        --port "$BACKEND_PORT"
  ) >> "$LOG_BACKEND" 2>&1 &
  BACKEND_PID=$!
  unset api_token
  register_owned "FastAPI Control Plane" "$BACKEND_PID" 0
fi

# --- Step 3: Check port 8081/8082 ownership & start Go Operator ---
operator_reuse=0
probe_busy=0
metrics_busy=0
port_is_listening "$OPERATOR_PROBE_PORT" && probe_busy=1
port_is_listening "$OPERATOR_METRICS_PORT" && metrics_busy=1

if (( probe_busy == 1 || metrics_busy == 1 )); then
  # Reuse if BOTH health and ShadowCast controller metrics are healthy
  if (( probe_busy == 1 && metrics_busy == 1 )) && \
     curl -sf --max-time 2 "$OPERATOR_PROBE_URL" >/dev/null 2>&1 && \
     curl -sf --max-time 2 "$OPERATOR_METRICS_URL" 2>/dev/null | grep -q "shadowcast_active_policies_total"; then
    log "INFO" "Go Operator already healthy on ports $OPERATOR_PROBE_PORT/$OPERATOR_METRICS_PORT (reusing external process; will not stop on exit)."
    operator_reuse=1
  else
    # Inspect owners safely — never kill unrelated processes
    for chk_port in "$OPERATOR_PROBE_PORT" "$OPERATOR_METRICS_PORT"; do
      if port_is_listening "$chk_port"; then
        owner_pid="$(get_port_pid "$chk_port")"
        owner_desc="$(describe_port_owner "$chk_port")"
        if is_verified_shadowcast_operator_pid "$owner_pid"; then
          log "WARN" "Stopping stale ShadowCast operator on port $chk_port ($owner_desc)"
          kill -TERM "$owner_pid" 2>/dev/null || true
          waited=0
          while kill -0 "$owner_pid" 2>/dev/null && (( waited < 30 )); do
            sleep 0.1
            waited=$(( waited + 1 ))
          done
          if kill -0 "$owner_pid" 2>/dev/null; then
            kill -KILL "$owner_pid" 2>/dev/null || true
            sleep 0.2
          fi
        else
          fail "Port conflict on port $chk_port owned by unrelated process ($owner_desc). Stop it or choose a different port before launching ShadowCast Cockpit."
        fi
      fi
    done
    # Re-verify ports are now free
    if port_is_listening "$OPERATOR_PROBE_PORT" || port_is_listening "$OPERATOR_METRICS_PORT"; then
      fail "Operator ports $OPERATOR_PROBE_PORT/$OPERATOR_METRICS_PORT are still occupied after stale-process check."
    fi
  fi
fi

if (( operator_reuse == 0 )); then
  log "INFO" "Starting Go Operator (xDS port 18000, Envoy listener ${ENVOY_INGRESS_LOCAL_PORT})..."
  printf '\n=== Go Operator started at %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG_OPERATOR"
  if command -v setsid >/dev/null 2>&1; then
    (
      cd "$PROJECT_DIR"
      exec env \
        ENVOY_LISTENER_PORT="${ENVOY_INGRESS_LOCAL_PORT}" \
        setsid go run ./cmd/main.go \
          --health-probe-bind-address=":${OPERATOR_PROBE_PORT}" \
          --metrics-bind-address=":${OPERATOR_METRICS_PORT}" \
          --metrics-secure=false \
          --prometheus-url="http://127.0.0.1:${PROM_LOCAL_PORT}"
    ) >> "$LOG_OPERATOR" 2>&1 &
    OPERATOR_PID=$!
    register_owned "Go Operator" "$OPERATOR_PID" 1
  else
    (
      cd "$PROJECT_DIR"
      exec env \
        ENVOY_LISTENER_PORT="${ENVOY_INGRESS_LOCAL_PORT}" \
        go run ./cmd/main.go \
          --health-probe-bind-address=":${OPERATOR_PROBE_PORT}" \
          --metrics-bind-address=":${OPERATOR_METRICS_PORT}" \
          --metrics-secure=false \
          --prometheus-url="http://127.0.0.1:${PROM_LOCAL_PORT}"
    ) >> "$LOG_OPERATOR" 2>&1 &
    OPERATOR_PID=$!
    register_owned "Go Operator" "$OPERATOR_PID" 0
  fi
fi

# --- Step 4: Start missing Kubernetes port-forwards (with Envoy recovery) ---
start_port_forward "Prometheus" "$PROM_SVC" "$PROM_READY_URL" "$LOG_PROM" PROM_PF_PID \
  "${PROM_LOCAL_PORT}:${PROM_REMOTE_PORT}"

if ! ensure_envoy_port_forward "startup"; then
  fail "Envoy failed readiness or traffic verification ($ENVOY_READY_URL / $ENVOY_TRAFFIC_URL). Check $LOG_ENVOY"
fi

start_port_forward "Grafana" "$GRAFANA_SVC" "$GRAFANA_HEALTH_URL" "$LOG_GRAFANA" GRAFANA_PF_PID \
  "${GRAFANA_LOCAL_PORT}:${GRAFANA_REMOTE_PORT}"

# --- Step 5: Verify all required services are healthy before launching GTK ---
log "INFO" "Waiting for FastAPI health ($BACKEND_METRICS_URL)..."
if ! wait_for_http "FastAPI" "$BACKEND_METRICS_URL" "$HEALTH_TIMEOUT_SEC" "${BACKEND_PID:-}"; then
  fail "FastAPI Control Plane failed health check at $BACKEND_METRICS_URL. Check $LOG_BACKEND"
fi
if ! curl -sf --max-time 3 "$BACKEND_HEALTH_URL" >/dev/null 2>&1; then
  fail "FastAPI /healthz failed at $BACKEND_HEALTH_URL. Check $LOG_BACKEND"
fi
log "INFO" "FastAPI is healthy."

log "INFO" "Waiting for Go Operator metrics ($OPERATOR_METRICS_URL)..."
if ! wait_for_http "Go Operator" "$OPERATOR_METRICS_URL" "$HEALTH_TIMEOUT_SEC" "${OPERATOR_PID:-}"; then
  fail "Go Operator failed metrics check at $OPERATOR_METRICS_URL. Check $LOG_OPERATOR"
fi
log "INFO" "Operator metrics available on port $OPERATOR_METRICS_PORT."

log "INFO" "Checking Prometheus ($PROM_READY_URL)..."
if ! wait_for_http "Prometheus" "$PROM_READY_URL" "$HEALTH_TIMEOUT_SEC" "${PROM_PF_PID:-}"; then
  fail "Prometheus failed readiness check at $PROM_READY_URL. Check $LOG_PROM"
fi
log "INFO" "Prometheus is ready."

log "INFO" "Checking Envoy ($ENVOY_READY_URL)..."
if ! is_envoy_ready; then
  fail "Envoy failed readiness check at $ENVOY_READY_URL (expected LIVE). Check $LOG_ENVOY"
fi
if ! is_envoy_traffic_reachable; then
  fail "Envoy traffic endpoint failed at $ENVOY_TRAFFIC_URL. Check $LOG_ENVOY"
fi
log "INFO" "Envoy is LIVE and traffic endpoint is reachable."

log "INFO" "Checking Grafana ($GRAFANA_HEALTH_URL)..."
if ! wait_for_http "Grafana" "$GRAFANA_HEALTH_URL" "$HEALTH_TIMEOUT_SEC" "${GRAFANA_PF_PID:-}"; then
  fail "Grafana failed health check at $GRAFANA_HEALTH_URL. Check $LOG_GRAFANA"
fi
log "INFO" "Grafana is healthy."

log "INFO" "All required services are ready."
start_envoy_monitor
log "INFO" "Launching ShadowCast Cockpit..."

# --- Step 6: Launch GTK4 Cockpit in foreground (trap runs on window close) ---
"$GTK_BIN"
ui_exit=$?
log "INFO" "ShadowCast Cockpit closed (exit=$ui_exit)."
exit "$ui_exit"
