#!/usr/bin/env bash
# ShadowCast One-Click Central Startup & Lifecycle Orchestrator
#
# Performs prerequisite & Kubernetes/Kind readiness checks with clear 6-step progress
# feedback, starts a stopped existing Kind cluster when safe, ensures required deployments
# exist in envoy.mode=xds without recreating working clusters, and delegates service
# lifecycle, port-forward recovery, single-instance locking, and clean shutdown to
# scripts/shadowcast-app.sh.
#
# Usage:
#   ./scripts/shadowcast-launcher.sh                  # Launch ShadowCast Cockpit
#   ./scripts/shadowcast-launcher.sh --install-desktop # Install/update desktop menu entry

set -euo pipefail

SCRIPT_REAL_PATH="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_REAL_PATH")" && pwd)"
PROJECT_DIR="${SHADOWCAST_HOME:-$(cd "$SCRIPT_DIR/.." && pwd)}"
APP_SCRIPT="$SCRIPT_DIR/shadowcast-app.sh"
STATE_DIR="${SHADOWCAST_STATE_DIR:-$HOME/.local/state/shadowcast}"
LOG_FILE="${SHADOWCAST_LAUNCHER_LOG:-$STATE_DIR/launcher.log}"
KIND_CLUSTER="${SHADOWCAST_KIND_CLUSTER:-shadowcast}"
K8S_NAMESPACE="${SHADOWCAST_NAMESPACE:-default}"

mkdir -p "$STATE_DIR"

step_line() {
  local label="$1"
  local status="$2"
  printf '%-44s %s\n' "$label" "$status"
  printf '[%s] %s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$label" "$status" >> "$LOG_FILE"
}

show_error() {
  local msg="$1"
  printf 'ERROR: %s\n' "$msg" >&2
  printf '[%s] [ERROR] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$msg" >> "$LOG_FILE"
  if [[ "${SHADOWCAST_NO_DIALOG:-0}" != "1" ]]; then
    if command -v zenity >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
      zenity --error --title="ShadowCast — Startup Error" --width=500 \
        --text="$msg\n\nLog: $LOG_FILE" >/dev/null 2>&1 || true
    elif command -v notify-send >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
      notify-send -u critical -a "ShadowCast Cockpit" "ShadowCast Startup Error" "$msg" >/dev/null 2>&1 || true
    fi
  fi
}

install_desktop_entry() {
  local bin_dir="$HOME/.local/bin"
  local apps_dir="$HOME/.local/share/applications"
  local icon_path="$PROJECT_DIR/desktop-gtk/shadowcast_gtk/assets/icons/hicolor/scalable/apps/io.shadowcast.Desktop.svg"
  local target_bin="$bin_dir/shadowcast-launcher.sh"
  local desktop_file="$apps_dir/shadowcast.desktop"

  mkdir -p "$bin_dir" "$apps_dir"
  ln -sf "$PROJECT_DIR/scripts/shadowcast-launcher.sh" "$target_bin"

  cat > "$desktop_file" <<EOF
[Desktop Entry]
Type=Application
Name=ShadowCast Cockpit
GenericName=Traffic Shadowing Monitor
Comment=One-click launcher for ShadowCast Kubernetes traffic shadowing and live telemetry
Exec=${target_bin}
Path=${PROJECT_DIR}
Icon=${icon_path}
Terminal=false
Categories=Development;System;Network;Monitor;
StartupNotify=true
StartupWMClass=io.shadowcast.Desktop
EOF
  chmod +x "$desktop_file"
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$apps_dir" >/dev/null 2>&1 || true
  printf 'Installed desktop launcher: %s -> %s\n' "$desktop_file" "$target_bin"
}

if [[ "${1:-}" == "--install-desktop" ]]; then
  install_desktop_entry
  exit 0
fi

# Non-destructive early single-instance check (shadowcast-app.sh holds the actual flock).
LOCK_FILE="$STATE_DIR/launcher.lock"
if [[ -e "$LOCK_FILE" ]] && ! flock -n "$LOCK_FILE" true 2>/dev/null; then
  printf 'ShadowCast Cockpit is already running.\n'
  if [[ "${SHADOWCAST_NO_DIALOG:-0}" != "1" ]] && command -v notify-send >/dev/null 2>&1 && [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
    notify-send -a "ShadowCast Cockpit" "ShadowCast Cockpit" "ShadowCast Cockpit is already running." >/dev/null 2>&1 || true
  fi
  exit 0
fi

printf 'Starting ShadowCast...\n\n'

# --- [1/6] System dependencies ---
MISSING=()
for tool in docker kubectl helm go python3 curl ss flock; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    MISSING+=("$tool")
  fi
done
if (( ${#MISSING[@]} > 0 )); then
  step_line "[1/6] Checking system dependencies" "FAIL"
  show_error "Missing required tool(s): ${MISSING[*]}. Please install them before launching ShadowCast."
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  step_line "[1/6] Checking system dependencies" "FAIL"
  show_error "Docker daemon is not running. Start Docker (e.g. 'sudo systemctl start docker') and try again."
  exit 1
fi
if [[ ! -x "$APP_SCRIPT" ]]; then
  step_line "[1/6] Checking system dependencies" "FAIL"
  show_error "Launcher helper not executable: $APP_SCRIPT"
  exit 1
fi
step_line "[1/6] Checking system dependencies" "DONE"

# --- [2/6] Kubernetes / Kind cluster ---
if ! kubectl cluster-info >/dev/null 2>&1; then
  KIND_NODE="${KIND_CLUSTER}-control-plane"
  if docker ps -a --format '{{.Names}}' | grep -qx "$KIND_NODE"; then
    printf '[%s] Starting stopped Kind container %s...\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$KIND_NODE" >> "$LOG_FILE"
    docker start "$KIND_NODE" >/dev/null 2>&1 || {
      step_line "[2/6] Checking Kubernetes cluster" "FAIL"
      show_error "Failed to start existing Kind container '$KIND_NODE'."
      exit 1
    }
    waited=0
    until kubectl cluster-info >/dev/null 2>&1 || (( waited >= 45 )); do
      sleep 1
      waited=$(( waited + 1 ))
    done
  fi
fi
if ! kubectl cluster-info >/dev/null 2>&1; then
  step_line "[2/6] Checking Kubernetes cluster" "FAIL"
  show_error "Kubernetes cluster is not reachable. Ensure Kind cluster '$KIND_CLUSTER' exists and kubeconfig is configured."
  exit 1
fi
step_line "[2/6] Checking Kubernetes cluster" "DONE"

# --- [3/6] Verify ShadowCast deployment & dynamic xDS mode ---
for dep in envoy-proxy prometheus-server grafana; do
  if ! kubectl get deployment "$dep" -n "$K8S_NAMESPACE" >/dev/null 2>&1; then
    step_line "[3/6] Verifying ShadowCast deployment" "FAIL"
    show_error "Required deployment '$dep' not found in namespace '$K8S_NAMESPACE'. Deploy the Helm chart with '--set envoy.mode=xds' first."
    exit 1
  fi
done

# Ensure envoy-config uses dynamic xDS (never silently revert to static mode)
if ! kubectl get configmap envoy-config -n "$K8S_NAMESPACE" -o jsonpath='{.data.envoy-bootstrap\.yaml}' 2>/dev/null | grep -q "dynamic_resources:"; then
  step_line "[3/6] Verifying ShadowCast deployment" "FAIL"
  show_error "ConfigMap/envoy-config in namespace '$K8S_NAMESPACE' is not configured for dynamic xDS. Run: helm template shadowcast charts/shadowcast --set envoy.mode=xds -s templates/envoy-config.yaml -s templates/envoy-deployment.yaml | kubectl apply -f -"
  exit 1
fi
step_line "[3/6] Verifying ShadowCast deployment" "DONE"

# --- [4/6]–[6/6] Delegate service startup, health checks, lock, GTK launch, and cleanup ---
step_line "[4/6] Starting service connections" "STARTING"
step_line "[5/6] Checking backend health" "PENDING"
step_line "[6/6] Launching ShadowCast Cockpit" "PENDING"
printf '\nShadowCast stack supervisor running (logs: %s)\n' "$LOG_FILE"

export SHADOWCAST_HOME="$PROJECT_DIR"
export SHADOWCAST_NAMESPACE="$K8S_NAMESPACE"
exec "$APP_SCRIPT"
