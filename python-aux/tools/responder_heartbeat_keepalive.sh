#!/usr/bin/env bash
# Heartbeat keepalive for one responder message (M3, extended 2026-12-08).
# Usage: responder_heartbeat_keepalive.sh <message_id>
# Rewrites the responder heartbeat every 10 s while the message is being
# worked on, so the hook does not mistake a busy responder for a dead one
# and wake a duplicate fallback worker. Exits as soon as <message_id>
# appears in replied.jsonl (a progress reply counts: responder_send.py
# marks replied on the first send, after which the hook only mirrors and
# can no longer wake a duplicate replier for this message).
#
# Bound: 1800 s (30 min) at most (raised 2026-12-08, the operator item 3). Why 10 min: the progress rule sends a
# first reply for tasks expected to run >~60 s, but a task can turn out
# long only after a blocking tool call (browser, document, transcription)
# that runs minutes before any reply is possible; the old 120 s bound
# expired inside such calls and the hook woke a duplicate. 10 min covers
# those while still bounding the damage of a truly dead responder: after
# the bound the heartbeat goes stale, the hook's 90 s freshness check
# fails, and the fallback worker takes over. A longer/unbounded keepalive
# would mask a dead responder indefinitely, so do not raise this without
# a liveness signal from the responder itself.
# The heartbeat also carries message_id + keepalive_until so the hook can
# refuse to treat an over-age keepalive as alive even if ts looks fresh.
#
# Test overrides (defaults are the production values; overrides are
# clamped so they can only shorten the bound, never extend it):
#   WECHAT_KEEPALIVE_MAX_SECS, WECHAT_KEEPALIVE_INTERVAL_SECS,
#   WECHAT_KEEPALIVE_HEARTBEAT, WECHAT_KEEPALIVE_REPLIED
set -u
umask 077
MID="${1:?usage: responder_heartbeat_keepalive.sh <message_id>}"
case "$MID" in ''|*[!0-9]*) echo "bad message_id" >&2; exit 2 ;; esac
HB="${WECHAT_KEEPALIVE_HEARTBEAT:-$HOME/hooks/state/wechat-clawbot-responder-heartbeat.json}"
REPLIED="${WECHAT_KEEPALIVE_REPLIED:-$HOME/workspace/wechat-bridge/replied.jsonl}"
MAX_SECS="${WECHAT_KEEPALIVE_MAX_SECS:-1800}"
INTERVAL="${WECHAT_KEEPALIVE_INTERVAL_SECS:-10}"
case "$MAX_SECS" in ''|*[!0-9]*) MAX_SECS=1800 ;; esac
case "$INTERVAL" in ''|*[!0-9]*) INTERVAL=10 ;; esac
[ "$MAX_SECS" -gt 1800 ] && MAX_SECS=1800
[ "$INTERVAL" -lt 1 ] && INTERVAL=1
[ "$INTERVAL" -gt 30 ] && INTERVAL=30
START=$(date +%s)
UNTIL=$((START + MAX_SECS))
while true; do
  if [ -f "$REPLIED" ] && grep -q "\"message_id\": $MID[,}]" "$REPLIED"; then
    exit 0
  fi
  NOW=$(date +%s)
  if [ "$NOW" -ge "$UNTIL" ]; then
    exit 0
  fi
  printf '{"ts": %s, "message_id": %s, "keepalive_until": %s}' \
    "$NOW" "$MID" "$UNTIL" > "$HB"
  chmod 0600 "$HB" 2>/dev/null || true
  # Sleep one interval, but not past the bound.
  REMAIN=$((UNTIL - NOW))
  if [ "$REMAIN" -lt "$INTERVAL" ]; then
    sleep "$REMAIN"
  else
    sleep "$INTERVAL"
  fi
done
