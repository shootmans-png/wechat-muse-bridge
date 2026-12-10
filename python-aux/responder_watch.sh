#!/usr/bin/env bash
# Watcher for the persistent Luna responder: polls responder_check.py
# every 2s (which also writes the heartbeat). Exits 0 printing the NEW
# message JSON the moment one appears; exits 1 after 3 check errors.
# M3: when a message is found, a detached heartbeat keepalive is started
# so the responder's heartbeat stays fresh while it works on the reply
# (up to 600 s; see the keepalive script for why); the keepalive exits
# once the message is in replied.jsonl (a progress reply counts).
set -u
CHECK="$HOME/workspace/wechat-bridge/responder_check.py"
KEEPALIVE="$HOME/workspace/wechat-bridge/tools/responder_heartbeat_keepalive.sh"
fails=0
PENDING_FILE="$HOME/workspace/wechat-bridge/state/pending-delegations.jsonl"
PENDING_INTERVAL="${WECHAT_PENDING_INTERVAL_SECS:-20}"
case "$PENDING_INTERVAL" in ''|*[!0-9]*) PENDING_INTERVAL=20 ;; esac
WATCH_START=$(date +%s)
while true; do
  # Login-expiry alert (the operator 2026-12-08): wake responder once per alert.
  if tail -5 "$HOME/workspace/wechat-bridge/serve.log" 2>/dev/null | grep -q "Token invalid"; then
    ALERT_MARK="$HOME/workspace/wechat-bridge/state/login-alerted"
    if [ ! -f "$ALERT_MARK" ]; then
      touch "$ALERT_MARK"
      echo '{"login_alert": true}'
      exit 0
    fi
  fi
  if [ -s "$PENDING_FILE" ]; then
    NOW=$(date +%s)
    if [ $((NOW - WATCH_START)) -ge "$PENDING_INTERVAL" ]; then
      echo '{"pending_check": true}'
      exit 0
    fi
  fi
  OUT=$(python3 "$CHECK" 2>/dev/null) || OUT=""
  if [ -z "$OUT" ]; then
    fails=$((fails + 1))
    if [ "$fails" -ge 3 ]; then echo "WATCHER-FAIL check-error-x3"; exit 1; fi
  else
    fails=0
    if [ "$OUT" != "NONE" ]; then
      MID=$(printf '%s' "$OUT" | python3 -c "import sys,json; print(json.loads(sys.stdin.read()).get('message_id') or '')" 2>/dev/null)
      if [ -n "$MID" ]; then
        nohup "$KEEPALIVE" "$MID" >/dev/null 2>&1 &
      fi
      echo "$OUT"; exit 0
    fi
  fi
  sleep 0.5
done
