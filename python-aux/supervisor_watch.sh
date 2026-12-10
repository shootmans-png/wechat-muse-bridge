#!/usr/bin/env bash
# Watcher for the platform supervisor agent: polls the Rust listener
# every 10s and writes a heartbeat each poll. Exits 10 printing
# LISTENER-DEAD the moment the listener is gone; the supervisor agent
# then restarts the listener via background exec and reruns this watcher.
# This script runs in the cloud computer and dies on VM replacement;
# the supervisor agent session lives on the platform and reruns it.
set -u
HEARTBEAT="$HOME/hooks/state/wechat-clawbot-supervisor-heartbeat.json"
mkdir -p "$(dirname "$HEARTBEAT")"
while true; do
  printf '{"ts": %s}\n' "$(date +%s)" > "$HEARTBEAT"
  if ! pgrep -f "wechat-bridge-rs serve --daemo[n]$" >/dev/null 2>&1; then
    echo "LISTENER-DEAD"
    exit 10
  fi
  sleep 10
done
