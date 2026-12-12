#!/usr/bin/env bash
# Watcher for the persistent Luna responder: polls responder_check.py
# every 0.5s (which also writes the heartbeat). Exits 0 printing the NEW
# message JSON the moment one appears; exits 1 after 3 check errors.
# M3/P1: when a message is found, a detached heartbeat keepalive is
# started; it writes only the script signal, capped at 600 s from
# the last agent beat, and never renews the lease (see keepalive).
# Bounded poll (heartbeat P1): this watcher exits with
# {"heartbeat_check": true} after WECHAT_WATCHER_MAX_SECS (default
# 300 s) even when idle, so the responder agent itself regularly
# returns, beats (session_id+stage) and renews its lease. An
# orphaned watcher therefore empty-spins at most one cycle instead
# of masking a dead session forever. Never wrap this in an outer
# while-true loop that swallows the heartbeat_check wake.
#
# Task registry (audit step 4 + framework P0-1, 2026-12-12): tickets
# register ALL delegated work (subagent/main/own long tasks); direct
# answers need none. tasks/ is scanned at most every
# WECHAT_PENDING_INTERVAL_SECS (default 20 s) and only when ticket files
# exist -- no per-iteration Python spawn. An unfinished, non-stale ticket
# wakes the responder with {"pending_check": true}. A stale ticket
# (deadline_at passed by >3600 s, or created_at >86400 s ago) no longer
# wakes forever: it is reported once via {"ticket_alert": true, ...}
# (marker state/expired-ticket-alerts.json) and stays visible in
# status.py/self_heal.py until closed. Tickets are never deleted here.
# Corrupt ticket JSON is reported the same way, once per file version.
# P0-1 watcher盯账: an unfinished ticket whose ball is in our court
# wakes immediately with {"task_check": <id>, "reason": ...} instead of
# a bare pending_check: result_ready/result file unreported >120 s,
# waiting_approval un-notified or >300 s, deadline passed, or a closed
# ticket whose typing loop is still alive (typing_orphan). Thresholds:
# WECHAT_RESULT_UNREPORTED_SECS / WECHAT_APPROVAL_STALE_SECS.
# Mirror async (cleanup batch E, 2026-12-12): mirroring is off the
# serial reply path. On the pending-scan cadence, if unacked mirror
# pairs exist and the oldest is older than
# WECHAT_MIRROR_WAKE_SECS (default 45 s), wake once with
# {"mirror_check": true} so the responder batch-drains
# (mirror_queue.py next-batch/ack-batch). New messages always win:
# this check runs only on scan ticks, the message poll runs every
# 0.5 s, and a mirror wake never preempts a found message.
set -u
CHECK="$HOME/workspace/wechat-bridge/responder_check.py"
KEEPALIVE="$HOME/workspace/wechat-bridge/tools/responder_heartbeat_keepalive.sh"
fails=0
TASKS_DIR="$HOME/workspace/wechat-bridge/tasks"
ALERT_MARKER="${WECHAT_TICKET_ALERT_MARKER:-$HOME/workspace/wechat-bridge/state/expired-ticket-alerts.json}"
PENDING_INTERVAL="${WECHAT_PENDING_INTERVAL_SECS:-20}"
case "$PENDING_INTERVAL" in ''|*[!0-9]*) PENDING_INTERVAL=20 ;; esac
[ "$PENDING_INTERVAL" -lt 1 ] && PENDING_INTERVAL=20
# EPOCHSECONDS (bash >=5 builtin) instead of forking `date` per poll.
WATCH_START=$EPOCHSECONDS
ITER=0
NEXT_SCAN=$((WATCH_START + PENDING_INTERVAL))
WATCHER_MAX="${WECHAT_WATCHER_MAX_SECS:-300}"
case "$WATCHER_MAX" in ''|*[!0-9]*) WATCHER_MAX=300 ;; esac
[ "$WATCHER_MAX" -lt 1 ] && WATCHER_MAX=300
[ "$WATCHER_MAX" -gt 300 ] && WATCHER_MAX=300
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
checks = []    # (priority, task_id, reason) P0-1盯账 wakes
result_secs = int(os.environ.get("WECHAT_RESULT_UNREPORTED_SECS") or 120)
approval_secs = int(os.environ.get("WECHAT_APPROVAL_STALE_SECS") or 300)
state_dir = os.path.join(os.path.dirname(d.rstrip("/")), "state")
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
    tid = str(t.get("task_id") or n[:-5])
    stage = t.get("stage")
    stage_at = t.get("stage_at") or {}
    if t.get("status") not in ("queued", "running", "waiting_approval"):
        # Typing orphan: ticket closed/done but typing loop still alive.
        mid = t.get("message_id")
        if isinstance(mid, int):
            pid_path = os.path.join(state_dir, "typing-%d.pid" % mid)
            try:
                pid = int(open(pid_path).read().strip())
                cmd = open("/proc/%d/cmdline" % pid, "rb").read()
                if b"typing_keepalive.py" in cmd and str(mid).encode() in cmd:
                    checks.append((4, tid, "typing_orphan"))
            except Exception:
                pass
        continue
    deadline = parse_iso(t.get("deadline_at"))
    created = parse_iso(t.get("created_at"))
    if ((deadline is not None and now > deadline + 3600)
            or (created is not None and now - created > 86400)):
        expired[tid] = str(t.get("deadline_at") or t.get("created_at") or "")
        continue
    active += 1
    # Result waiting unreported: ball in our court, short fuse.
    ready = parse_iso(stage_at.get("result_ready"))
    if ready is None:
        rp = os.path.join(d, tid + ".result.json")
        try:
            ready = os.path.getmtime(rp)
        except OSError:
            ready = None
    if (ready is not None and "reported" not in stage_at
            and now - ready > result_secs):
        checks.append((1, tid, "result_unreported"))
    elif t.get("status") == "waiting_approval":
        since = parse_iso(stage_at.get("waiting_approval")) or created
        if not t.get("approval_notified_at"):
            checks.append((2, tid, "approval_unnotified"))
        elif since is not None and now - since > approval_secs:
            checks.append((2, tid, "approval_stale"))
    elif deadline is not None and now > deadline:
        checks.append((3, tid, "overdue"))
# Approval registry: waiting approval past reminder fuse (P0-2).
try:
    with open(os.path.join(state_dir, "approval-registry.json"),
              encoding="utf-8") as f:
        for rec in (json.load(f).get("approvals") or []):
            if rec.get("status") == "waiting":
                since = parse_iso(rec.get("notified_at"))
                reminded = parse_iso(rec.get("last_reminded_at"))
                ref = reminded or since
                if ref is not None and now - ref > approval_secs:
                    checks.append((2, str(rec.get("task_id") or rec.get("id")),
                                   "approval_reminder"))
except Exception:
    pass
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
elif checks:
    checks.sort()
    print(json.dumps({"task_check": checks[0][1], "reason": checks[0][2],
                      "pending_check": True}, ensure_ascii=False))
elif active:
    print('{"pending_check": true}')
else:
    print("NONE")
PYEOF
}
while true; do
  ITER=$((ITER + 1))
  # Login-expiry alert (Bruce 2026-12-08): wake responder once per
  # alert. Checked every 10th poll (~5 s, incl. the first) instead
  # of forking tail+grep every 0.5 s; login expiry is not a
  # sub-second event and the alert marker makes it once-only anyway.
  if [ $((ITER % 10)) -eq 1 ] && tail -5 "$HOME/workspace/wechat-bridge/serve.log" 2>/dev/null | grep -q "Token invalid"; then
    ALERT_MARK="$HOME/workspace/wechat-bridge/state/login-alerted"
    if [ ! -f "$ALERT_MARK" ]; then
      touch "$ALERT_MARK"
      echo '{"login_alert": true}'
      exit 0
    fi
  fi
  NOW=$EPOCHSECONDS
  if [ $((NOW - WATCH_START)) -ge "$WATCHER_MAX" ]; then
    echo '{"heartbeat_check": true}'
    exit 0
  fi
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
    # Batch E mirror wake (see header): oldest unacked pair older
    # than the threshold => batch-drain wake. Cheap: one python
    # spawn per scan tick, only when queue file is newer than ack.
    MIRROR_WAKE_SECS="${WECHAT_MIRROR_WAKE_SECS:-45}"
    case "$MIRROR_WAKE_SECS" in ''|*[!0-9]*) MIRROR_WAKE_SECS=45 ;; esac
    _mq="$HOME/workspace/wechat-bridge/mirror-queue.jsonl"
    _ma="$HOME/workspace/wechat-bridge/mirror-queue-ack.jsonl"
    if [ -f "$_mq" ] && { [ ! -f "$_ma" ] || [ "$_mq" -nt "$_ma" ]; }; then
      _mirror_age=$(python3 - "$_mq" "$_ma" <<'PYEOF' 2>/dev/null || echo -1
import json, sys, time
from datetime import datetime
acked = set()
try:
    for line in open(sys.argv[2], encoding="utf-8"):
        if line.strip():
            acked.add(json.loads(line).get("queue_id"))
except Exception:
    pass
oldest = None
try:
    for line in open(sys.argv[1], encoding="utf-8"):
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("queue_id") in acked:
            continue
        ts = r.get("ts")
        if ts:
            t = datetime.fromisoformat(
                ts.replace("Z", "+00:00")).timestamp()
            oldest = t if oldest is None else min(oldest, t)
except Exception:
    pass
print(int(time.time() - oldest) if oldest else -1)
PYEOF
)
      if [ "${_mirror_age:-"-1"}" -ge "$MIRROR_WAKE_SECS" ] 2>/dev/null; then
        echo "{\"mirror_check\": true, \"oldest_age_secs\": $_mirror_age}"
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
    if [ "$OUT" = '{"lease_lost": true}' ]; then
      echo "$OUT"; exit 3
    fi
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
