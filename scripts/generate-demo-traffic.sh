#!/usr/bin/env bash
# ShadowCast Phase 4 — Controlled Demo Traffic Generator
# Sends bounded HTTP requests through Envoy to populate Primary/Shadow metrics,
# latency histograms, 5xx rates, and Diferencia mismatch counters.

set -euo pipefail

TARGET_URL="${TARGET_URL:-http://127.0.0.1:10001/}"
RPS="${RPS:-4}"
DURATION_SEC="${DURATION_SEC:-60}"
REQUEST_TIMEOUT="${REQUEST_TIMEOUT:-3}"

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

Options:
  -u, --url <url>        Target URL (default: $TARGET_URL)
  -r, --rps <num>        Requests per second, 1..20 (default: $RPS)
  -d, --duration <sec>   Duration in seconds, 0 = run until Ctrl+C (default: $DURATION_SEC)
  -t, --timeout <sec>    Per-request timeout in seconds (default: $REQUEST_TIMEOUT)
  -h, --help             Show this help message

Environment overrides:
  TARGET_URL, RPS, DURATION_SEC, REQUEST_TIMEOUT

Example:
  $(basename "$0") --url http://127.0.0.1:10001/orders --rps 5 --duration 120
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -u|--url) TARGET_URL="$2"; shift 2 ;;
    -r|--rps) RPS="$2"; shift 2 ;;
    -d|--duration) DURATION_SEC="$2"; shift 2 ;;
    -t|--timeout) REQUEST_TIMEOUT="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if ! [[ "$RPS" =~ ^[0-9]+$ ]] || (( RPS < 1 || RPS > 20 )); then
  echo "Error: --rps must be an integer between 1 and 20 (safety cap)." >&2
  exit 1
fi

if ! [[ "$DURATION_SEC" =~ ^[0-9]+$ ]]; then
  echo "Error: --duration must be a non-negative integer." >&2
  exit 1
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "Error: curl is required." >&2
  exit 1
fi

INTERVAL=$(awk "BEGIN { printf \"%.4f\", 1 / $RPS }")
START_TS=$(date +%s)
TOTAL=0
OK_2XX=0
ERR_5XX=0
OTHER=0
STOP=0

cleanup() {
  STOP=1
}
trap cleanup INT TERM

echo "ShadowCast Demo Traffic Generator"
echo "  Target   : $TARGET_URL"
echo "  Rate     : ${RPS} req/s (interval ${INTERVAL}s)"
echo "  Duration : $( (( DURATION_SEC == 0 )) && echo 'until Ctrl+C' || echo "${DURATION_SEC}s" )"
echo "Press Ctrl+C to stop gracefully."
echo "---"

while (( STOP == 0 )); do
  NOW=$(date +%s)
  ELAPSED=$(( NOW - START_TS ))
  if (( DURATION_SEC > 0 && ELAPSED >= DURATION_SEC )); then
    break
  fi

  RESULT=$(curl -sS -o /dev/null -w "%{http_code} %{time_total}" \
    --max-time "$REQUEST_TIMEOUT" "$TARGET_URL" 2>/dev/null || echo "000 0")
  CODE="${RESULT%% *}"
  LAT="${RESULT##* }"
  TOTAL=$(( TOTAL + 1 ))

  if [[ "$CODE" =~ ^2 ]]; then
    OK_2XX=$(( OK_2XX + 1 ))
  elif [[ "$CODE" =~ ^5 ]]; then
    ERR_5XX=$(( ERR_5XX + 1 ))
  else
    OTHER=$(( OTHER + 1 ))
  fi

  printf "[%s] #%04d  HTTP %s  %ss  %s\n" "$(date +%H:%M:%S)" "$TOTAL" "$CODE" "$LAT" "$TARGET_URL"
  sleep "$INTERVAL" || true
done

echo "---"
echo "Stopped cleanly. Total=$TOTAL  2xx=$OK_2XX  5xx=$ERR_5XX  Other/Err=$OTHER"
