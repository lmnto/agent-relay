#!/usr/bin/env bash
# watchdog-template.sh -- generic health check + restart TEMPLATE.
#
# Free-Tier Agent Guard Kit. Dry-run is the DEFAULT: this script only
# reports what it would do unless you explicitly pass --execute.
#
# Before any real use:
#   1. Replace PLACEHOLDER_SERVICE with your real service name
#      (systemd unit name for `systemctl`, or service name for `service`).
#   2. Set HEALTH_URL (or HEALTH_CMD) to your service's health check.
#   3. Run it plain (dry-run) several times and read the output.
#   4. Only then consider --execute, ideally via cron/systemd timer.
#
# Usage:
#   bash watchdog-template.sh [--dry-run|--execute]
#        [--service NAME] [--health-url URL] [--timeout SECS]
#        [--health-cmd COMMAND]
#
# Health check, in order:
#   - HEALTH_CMD / --health-cmd if set (run via bash -c; exit 0 = healthy)
#   - curl -fsS --max-time <timeout> <HEALTH_URL> if curl exists
#   - wget -q -T <timeout> -O /dev/null <HEALTH_URL> if wget exists
#   - otherwise: report "no checker available" and exit 1 (no restart guess)
#
# Restart (execute mode only): `systemctl restart <service>` if
# systemctl exists, else `service <service> restart` if available.
# The placeholder service name is refused in execute mode.
#
# Exit codes: 0 healthy, or dry-run completed (healthy or not);
#             1 unhealthy + execute failed/refused, or no checker;
#             2 usage/config error (e.g. placeholder in execute mode).
#
# Env overrides: SERVICE, HEALTH_URL, HEALTH_CMD, TIMEOUT_SECS, DRY_RUN=1/0

set -u

SERVICE="${SERVICE:-your-agent-service}"          # <-- PLACEHOLDER: replace me
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8080/health}"  # <-- PLACEHOLDER endpoint
HEALTH_CMD="${HEALTH_CMD:-}"
TIMEOUT_SECS="${TIMEOUT_SECS:-5}"
DRY_RUN="${DRY_RUN:-1}"                           # dry-run by default

PLACEHOLDER_SERVICE="your-agent-service"

log() { printf '%s [watchdog] %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null || echo '?')" "$*"; }

usage() {
  cat <<'EOF'
Usage: watchdog-template.sh [--dry-run|--execute] [--service NAME]
                            [--health-url URL] [--timeout SECS]
                            [--health-cmd COMMAND]
Dry-run (the default) only reports. --execute may restart the service.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --execute) DRY_RUN=0 ;;
    --service) shift; [ $# -gt 0 ] || { usage >&2; exit 2; }; SERVICE="$1" ;;
    --health-url) shift; [ $# -gt 0 ] || { usage >&2; exit 2; }; HEALTH_URL="$1" ;;
    --health-cmd) shift; [ $# -gt 0 ] || { usage >&2; exit 2; }; HEALTH_CMD="$1" ;;
    --timeout) shift; [ $# -gt 0 ] || { usage >&2; exit 2; }; TIMEOUT_SECS="$1" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

case "$TIMEOUT_SECS" in
  ''|*[!0-9]*) echo "error: --timeout must be a non-negative integer (got: $TIMEOUT_SECS)" >&2; exit 2 ;;
esac

check_health() {
  if [ -n "$HEALTH_CMD" ]; then
    bash -c "$HEALTH_CMD" >/dev/null 2>&1
    return $?
  fi
  if command -v curl >/dev/null 2>&1; then
    curl -fsS --max-time "$TIMEOUT_SECS" -o /dev/null "$HEALTH_URL" 2>/dev/null
    return $?
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -q -T "$TIMEOUT_SECS" -O /dev/null "$HEALTH_URL" 2>/dev/null
    return $?
  fi
  return 127  # no checker available
}

restart_service() {
  if command -v systemctl >/dev/null 2>&1; then
    systemctl restart "$SERVICE"
    return $?
  fi
  if command -v service >/dev/null 2>&1; then
    service "$SERVICE" restart
    return $?
  fi
  log "no systemctl/service found; cannot restart '$SERVICE'"
  return 1
}

check_health
health_rc=$?
if [ "$health_rc" -eq 0 ]; then
  if [ -n "$HEALTH_CMD" ]; then
    log "healthy: $SERVICE (health-cmd)"
  else
    log "healthy: $SERVICE ($HEALTH_URL)"
  fi
  exit 0
fi

if [ "$health_rc" -eq 127 ] && [ -z "$HEALTH_CMD" ]; then
  log "no health checker available (install curl/wget or set HEALTH_CMD); not restarting blind"
  exit 1
fi

log "unhealthy: $SERVICE (health check exit $health_rc)"

if [ "$DRY_RUN" = "1" ]; then
  log "[dry-run] would restart '$SERVICE' -- rerun with --execute after editing placeholders and testing"
  exit 0
fi

if [ "$SERVICE" = "$PLACEHOLDER_SERVICE" ]; then
  log "refusing to restart placeholder service '$PLACEHOLDER_SERVICE'; edit SERVICE first"
  exit 2
fi

log "restarting '$SERVICE' ..."
if restart_service; then
  log "restart issued for '$SERVICE'"
  exit 0
fi
log "restart FAILED for '$SERVICE'"
exit 1
