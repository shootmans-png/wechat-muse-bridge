#!/usr/bin/env bash
# Heartbeat keepalive for one responder message (M3; heartbeat P1
# 2026-12-12, Bruce approved).
# Usage: responder_heartbeat_keepalive.sh <message_id>
# While the message is being worked on, writes only the SCRIPT
# signal via responder_heartbeat.py keepalive: agent_ts/session_id/
# stage are preserved untouched and the singleton lease is NEVER
# renewed here (only the responder agent's own beat renews it).
# Cap: 600 s from the last AGENT beat (or keepalive start for a
# legacy heartbeat with no agent signal). If the responder has not
# returned/beaten within the cap, this stops substituting, the
# heartbeat goes stale and the alarm can fire -- a healthy
# keepalive process must not mask a dead agent session. Delegated
# work beyond the cap is covered by the task-registry half of the
# down judgement (responder_heartbeat.assess), not by extending
# this bound. Exits as soon as <message_id> appears in
# replied.jsonl (a progress reply counts), or the agent beats for
# a different message.
# Heartbeat writes are atomic (tmp+rename, 0600, flock-guarded).
# Dedup (audit step 5):
# one keepalive per message_id via state/keepalive-<message_id>.pid;
# a second invocation for the same message exits 0 immediately if the
# recorded PID is a live keepalive for that message.
#
# Test overrides (defaults are the production values; overrides are
# clamped so they can only shorten the bound, never extend it):
#   WECHAT_KEEPALIVE_MAX_SECS, WECHAT_KEEPALIVE_INTERVAL_SECS,
#   WECHAT_KEEPALIVE_HEARTBEAT, WECHAT_KEEPALIVE_REPLIED,
#   WECHAT_KEEPALIVE_PIDFILE
set -u
umask 077
MID="${1:?usage: responder_heartbeat_keepalive.sh <message_id>}"
case "$MID" in ''|*[!0-9]*) echo "bad message_id" >&2; exit 2 ;; esac
HB="${WECHAT_KEEPALIVE_HEARTBEAT:-$HOME/hooks/state/wechat-clawbot-responder-heartbeat.json}"
REPLIED="${WECHAT_KEEPALIVE_REPLIED:-$HOME/workspace/wechat-bridge/replied.jsonl}"
PIDFILE="${WECHAT_KEEPALIVE_PIDFILE:-$HOME/workspace/wechat-bridge/state/keepalive-$MID.pid}"
MAX_SECS="${WECHAT_KEEPALIVE_MAX_SECS:-600}"
INTERVAL="${WECHAT_KEEPALIVE_INTERVAL_SECS:-10}"
case "$MAX_SECS" in ''|*[!0-9]*) MAX_SECS=600 ;; esac
case "$INTERVAL" in ''|*[!0-9]*) INTERVAL=10 ;; esac
[ "$MAX_SECS" -gt 600 ] && MAX_SECS=600
[ "$INTERVAL" -lt 1 ] && INTERVAL=1
[ "$INTERVAL" -gt 30 ] && INTERVAL=30
mkdir -p "$(dirname "$HB")" "$(dirname "$PIDFILE")"
# Claim the pidfile (noclobber). If a live keepalive for this message
# already holds it, exit; if the holder is dead/unrelated, take over.
OWNER=0
attempt=0
while [ "$attempt" -lt 2 ]; do
  attempt=$((attempt + 1))
  if (set -C; printf '%s\n' "$$" > "$PIDFILE") 2>/dev/null; then
    OWNER=1
    break
  fi
  HOLDER=$(cat "$PIDFILE" 2>/dev/null || true)
  case "$HOLDER" in ''|*[!0-9]*) HOLDER="" ;; esac
  if [ -n "$HOLDER" ] && [ -r "/proc/$HOLDER/cmdline" ]; then
    CMDLINE=$(tr '\0' ' ' < "/proc/$HOLDER/cmdline" 2>/dev/null || true)
    case "$CMDLINE" in
      *responder_heartbeat_keepalive*"$MID"*) exit 0 ;;
    esac
  fi
  # Stale or unrelated holder: remove only if unchanged, then retry.
  if [ "$(cat "$PIDFILE" 2>/dev/null || true)" = "$HOLDER" ]; then
    rm -f "$PIDFILE"
  fi
done
[ "$OWNER" -eq 1 ] || exit 0
chmod 0600 "$PIDFILE" 2>/dev/null || true
cleanup() {
  if [ "$(cat "$PIDFILE" 2>/dev/null || true)" = "$$" ]; then
    rm -f "$PIDFILE"
  fi
}
trap cleanup EXIT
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
  # Script-signal write only; rc 3 = cap reached (agent has not
  # returned), stop substituting so the alarm can fire.
  HB_PY="$(dirname "$0")/../responder_heartbeat.py"
  [ -f "$HB_PY" ] || HB_PY="$HOME/workspace/wechat-bridge/responder_heartbeat.py"
  if [ -f "$HB_PY" ]; then
    WECHAT_RESPONDER_HEARTBEAT="$HB" python3 "$HB_PY" keepalive \
      --message-id "$MID" --until "$UNTIL" >/dev/null 2>&1
    [ "$?" -eq 3 ] && exit 0
  else
    HB_TMP="$HB.tmp.$$"
    printf '{"ts": %s, "message_id": %s, "keepalive_until": %s}' \
      "$NOW" "$MID" "$UNTIL" > "$HB_TMP"
    chmod 0600 "$HB_TMP" 2>/dev/null || true
    mv -f "$HB_TMP" "$HB"
  fi
  # Sleep one interval, but not past the bound.
  REMAIN=$((UNTIL - NOW))
  if [ "$REMAIN" -lt "$INTERVAL" ]; then
    sleep "$REMAIN"
  else
    sleep "$INTERVAL"
  fi
done
