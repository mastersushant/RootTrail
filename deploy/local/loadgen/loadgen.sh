#!/bin/sh
# Steady demo traffic against podinfo: ~5 req/s, ~2% of requests hit /status/500.
TARGET="${TARGET:-http://podinfo:9898}"
SLEEP="${LOADGEN_SLEEP:-0.2}"
ERROR_EVERY="${LOADGEN_ERROR_EVERY:-50}"
echo "loadgen: target=$TARGET sleep=$SLEEP error_every=$ERROR_EVERY"
i=0; errs=0
while true; do
  i=$((i + 1))
  case $((i % 4)) in
    0) path="/" ;;
    1) path="/api/info" ;;
    2) path="/version" ;;
    3) path="/env" ;;
  esac
  if [ $((i % ERROR_EVERY)) -eq 0 ]; then path="/status/500"; fi
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -A roottrail-loadgen "$TARGET$path")
  case "$code" in 5*|000) errs=$((errs + 1)) ;; esac
  if [ $((i % 300)) -eq 0 ]; then echo "loadgen: sent=$i errors=$errs"; fi
  touch /tmp/heartbeat   # healthcheck: loop alive (independent of podinfo health)
  sleep "$SLEEP"
done
