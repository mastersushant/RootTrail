#!/bin/sh
# Fault traffic for scripts/trigger-fault.ps1 (compose service "faultgen", profile "fault").
#   FAULT_MODE=errors  -> hammer /status/500 (DemoHighErrorRate)
#   FAULT_MODE=latency -> slow /delay/2 requests (DemoHighLatency)
TARGET="${TARGET:-http://podinfo:9898}"
MODE="${FAULT_MODE:-errors}"
MINUTES="${FAULT_MINUTES:-3}"
CONC="${FAULT_CONCURRENCY:-4}"
end=$(( $(date +%s) + MINUTES * 60 ))
echo "fault: mode=$MODE minutes=$MINUTES concurrency=$CONC target=$TARGET"
worker() {
  while [ "$(date +%s)" -lt "$end" ]; do
    case "$MODE" in
      errors)  curl -s -o /dev/null --max-time 5  -A roottrail-fault "$TARGET/status/500"; sleep 0.1 ;;
      latency) curl -s -o /dev/null --max-time 10 -A roottrail-fault "$TARGET/delay/2" ;;
      *) echo "unknown FAULT_MODE $MODE"; exit 2 ;;
    esac
  done
}
n=0
while [ "$n" -lt "$CONC" ]; do worker & n=$((n + 1)); done
wait
echo "fault: done"
