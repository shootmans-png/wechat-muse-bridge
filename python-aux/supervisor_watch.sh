#!/usr/bin/env bash
# Watcher for the platform supervisor agent: polls the Rust listener
# every 10s and writes a heartbeat each poll. Exits 10 printing
# LISTENER-DEAD the moment the listener is gone; the supervisor agent
# then restarts the listener via background exec and reruns this watcher.
# This script runs in the cloud computer and dies on VM replacement;
# the supervisor agent session lives on the platform and reruns it.
# Heartbeat policy (audit step 5, SESSION-RESPAWN.md section 2): atomic
# tmp+rename write, mode 0600; readers treat age >= 90 s as stale.
set -u
umask 077
HEARTBEAT="$HOME/hooks/state/wechat-clawbot-supervisor-heartbeat.json"
mkdir -p "$(dirname "$HEARTBEAT")"
while true; do
  HB_TMP="$HEARTBEAT.tmp.$$"
  printf '{"ts": %s}\n' "$(date +%s)" > "$HB_TMP"
  chmod 0600 "$HB_TMP" 2>/dev/null || true
  mv -f "$HB_TMP" "$HEARTBEAT"
  if ! pgrep -f "wechat-bridge-rs serve --daemo[n]$" >/dev/null 2>&1; then
    echo "LISTENER-DEAD"
    exit 10
  fi
  sleep 10
done
