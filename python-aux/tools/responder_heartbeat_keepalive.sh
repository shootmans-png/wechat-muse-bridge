#!/usr/bin/env bash
# Heartbeat keepalive for one responder message (M3, extended 2026-12-08).
# Usage: responder_heartbeat_keepalive.sh <message_id>
# Rewrites the responder heartbeat every 10 s while the message is being
# worked on, so the hook does not mistake a busy responder for a dead one
# and wake a duplicate fallback worker. Exits as soon as <message_id>
# appears in replied.jsonl (a progress reply counts). Note (audit
# 2026-12-12): the hook is health-only now; after a progress reply a long
# task has no heartbeat writer and can look stale at 90 s. That false-down
# window is handled by the respawn pre-check in SESSION-RESPAWN.md
# section 4, not by extending this bound.
#
# Bound: 1800 s (30 min) at most (raised 2026-12-08, the operator item 3). The progress rule sends a
# first reply for tasks expected to run >~60 s, but a task can turn out
# long only after a blocking tool call (browser, document, transcription)
# that runs minutes before any reply is possible; the old 120 s bound
# expired inside such calls and the hook woke a duplicate. The bound
# covers those while still bounding the damage of a truly dead responder:
# after the bound the heartbeat goes stale, the hook's 90 s freshness
# check fails, and the fallback worker takes over. A longer/unbounded
# keepalive would mask a dead responder indefinitely, so do not raise
# this without a liveness signal from the responder itself.
# The heartbeat also carries message_id + keepalive_until so readers can
# refuse to treat an over-age keepalive as alive even if ts looks fresh
# (now > keepalive_until + 90 => stale; SESSION-RESPAWN.md section 2).
# Heartbeat writes are atomic (tmp+rename, 0600). Dedup (audit step 5):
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
MAX_SECS="${WECHAT_KEEPALIVE_MAX_SECS:-1800}"
INTERVAL="${WECHAT_KEEPALIVE_INTERVAL_SECS:-10}"
case "$MAX_SECS" in ''|*[!0-9]*) MAX_SECS=1800 ;; esac
case "$INTERVAL" in ''|*[!0-9]*) INTERVAL=10 ;; esac
[ "$MAX_SECS" -gt 1800 ] && MAX_SECS=1800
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
  HB_TMP="$HB.tmp.$$"
  printf '{"ts": %s, "message_id": %s, "keepalive_until": %s}' \
    "$NOW" "$MID" "$UNTIL" > "$HB_TMP"
  chmod 0600 "$HB_TMP" 2>/dev/null || true
  mv -f "$HB_TMP" "$HB"
  # Sleep one interval, but not past the bound.
  REMAIN=$((UNTIL - NOW))
  if [ "$REMAIN" -lt "$INTERVAL" ]; then
    sleep "$REMAIN"
  else
    sleep "$INTERVAL"
  fi
done
