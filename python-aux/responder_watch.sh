#!/usr/bin/env bash
# Watcher for the persistent Luna responder: polls responder_check.py
# every 0.5s (which also writes the heartbeat). Exits 0 printing the NEW
# message JSON the moment one appears; exits 1 after 3 check errors.
# M3: when a message is found, a detached heartbeat keepalive is started
# so the responder's heartbeat stays fresh while it works on the reply
# (up to 1800 s; see the keepalive script for why); the keepalive exits
# once the message is in replied.jsonl (a progress reply counts).
#
# Task tickets (audit step 4, 2026-12-12): in direct mode a ticket exists
# only for a genuinely forwarded task. tasks/ is scanned at most every
# WECHAT_PENDING_INTERVAL_SECS (default 20 s) and only when ticket files
# exist -- no per-iteration Python spawn. An unfinished, non-stale ticket
# wakes the responder with {"pending_check": true}. A stale ticket
# (deadline_at passed by >3600 s, or created_at >86400 s ago) no longer
# wakes forever: it is reported once via {"ticket_alert": true, ...}
# (marker state/expired-ticket-alerts.json) and stays visible in
# status.py/self_heal.py until closed. Tickets are never deleted here.
# Corrupt ticket JSON is reported the same way, once per file version.
set -u
CHECK="$HOME/workspace/wechat-bridge/responder_check.py"
KEEPALIVE="$HOME/workspace/wechat-bridge/tools/responder_heartbeat_keepalive.sh"
fails=0
TASKS_DIR="$HOME/workspace/wechat-bridge/tasks"
ALERT_MARKER="${WECHAT_TICKET_ALERT_MARKER:-$HOME/workspace/wechat-bridge/state/expired-ticket-alerts.json}"
PENDING_INTERVAL="${WECHAT_PENDING_INTERVAL_SECS:-20}"
case "$PENDING_INTERVAL" in ''|*[!0-9]*) PENDING_INTERVAL=20 ;; esac
[ "$PENDING_INTERVAL" -lt 1 ] && PENDING_INTERVAL=20
WATCH_START=$(date +%s)
NEXT_SCAN=$((WATCH_START + PENDING_INTERVAL))
scan_tasks() {
  python3 - "$TASKS_DIR" "$ALERT_MARKER" <<'PYEOF' 2>/dev/null
import json, os, sys, time
from datetime import datetime
d, marker_path = sys.argv[1], sys.argv[2]
now = time.time()
def parse_iso(v):
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None
try:
    names = os.listdir(d)
except OSError:
    print("NONE"); sys.exit(0)
active = 0
expired = {}   # task_id -> deadline/created marker value
corrupt = {}   # filename -> mtime
for n in names:
    if not n.endswith(".json") or n.endswith(".result.json"):
        continue
    path = os.path.join(d, n)
    try:
        with open(path, encoding="utf-8") as f:
            t = json.load(f)
    except Exception:
        try:
            corrupt[n] = int(os.path.getmtime(path))
        except OSError:
            corrupt[n] = 0
        continue
    if t.get("status") not in ("queued", "running", "waiting_approval"):
        continue
    deadline = parse_iso(t.get("deadline_at"))
    created = parse_iso(t.get("created_at"))
    if ((deadline is not None and now > deadline + 3600)
            or (created is not None and now - created > 86400)):
        expired[str(t.get("task_id") or n)] = str(
            t.get("deadline_at") or t.get("created_at") or "")
    else:
        active += 1
# Report each expired/corrupt ticket once (per deadline/mtime version).
try:
    with open(marker_path, encoding="utf-8") as f:
        marker = json.load(f)
except Exception:
    marker = {}
seen_expired = marker.get("expired") or {}
seen_corrupt = marker.get("corrupt") or {}
new_expired = [k for k, v in expired.items() if seen_expired.get(k) != v]
new_corrupt = [k for k, v in corrupt.items() if seen_corrupt.get(k) != v]
if new_expired or new_corrupt:
    marker = {"expired": {**seen_expired, **expired},
              "corrupt": {**seen_corrupt, **corrupt}}
    try:
        os.makedirs(os.path.dirname(marker_path), exist_ok=True)
        tmp = "%s.tmp.%d" % (marker_path, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(marker, f, ensure_ascii=False)
        os.replace(tmp, marker_path)
        os.chmod(marker_path, 0o600)
    except OSError:
        pass
    print(json.dumps({"ticket_alert": True,
                      "expired_task_ids": sorted(new_expired),
                      "corrupt_task_files": sorted(new_corrupt)},
                     ensure_ascii=False))
elif active:
    print('{"pending_check": true}')
else:
    print("NONE")
PYEOF
}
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
  NOW=$(date +%s)
  if [ "$NOW" -ge "$NEXT_SCAN" ]; then
    NEXT_SCAN=$((NOW + PENDING_INTERVAL))
    set -- "$TASKS_DIR"/*.json
    if [ -e "$1" ]; then
      SCAN_OUT=$(scan_tasks) || SCAN_OUT=""
      if [ -n "$SCAN_OUT" ] && [ "$SCAN_OUT" != "NONE" ]; then
        echo "$SCAN_OUT"
        exit 0
      fi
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
