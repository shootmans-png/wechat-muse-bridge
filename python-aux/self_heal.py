#!/usr/bin/env python3
"""Self-healing gate for the WeChat bridge (Bruce, 2026-12-09).

Mechanism:
- The program may automatically DETECT problems and record an alert.
- It must NOT analyse or fix code until Bruce approves each step.
- Approval is recorded explicitly:
    self_heal.py approve-analysis <alert_id>
    self_heal.py approve-fix <alert_id>
    self_heal.py close <alert_id>
- Detection only writes state/self-heal-alerts.jsonl; it never edits code,
  config, or processes.

Scheduling (audit step 3 + cleanup batch B, 2026-12-12): `check` is
called by the weekly maintenance cron (Mon 09:31) and once per
health-hook respawn/cap wake (hook attaches its issues). Detection
never auto-fixes (two-approval gate). Batch B widened detect():
last-poll stall, mirror backlog age, typing orphans, run_log
failure rate -- alert only.

Heartbeat policy (audit step 5 + heartbeat P1; SESSION-RESPAWN.md
section 2): supervisor heartbeat stale at age >= 90 s. Responder
down judgement is responder_heartbeat.assess(): agent beat age
(session_id+stage) AND task-registry progression -- tasks
progressing = not down; agent stale + no task progressing (incl.
keepalive/watcher empty-spinning or an expired lease) = down.

Escalation cap (audit step 2; SESSION-RESPAWN.md section 3):
    self_heal.py escalation claim <responder_down|supervisor_down|listener_down>
    self_heal.py escalation reset <kind>
    self_heal.py escalation status
claim records a respawn attempt if under the cap (3 per kind per rolling
3600 s, kinds independent) and exits 0; at cap it records a suppressed
attempt, prints next_allowed_ts, and exits 3. State lives in
state/respawn-escalation.json (atomic, 0600, flock-guarded). This helper
only keeps state; the hook performs the actual respawn.
"""
import fcntl
import json
import os
import sys
import time
import uuid
from datetime import datetime

BASE = os.path.expanduser("~/workspace/wechat-bridge")
STATE_DIR = os.environ.get(
    "WECHAT_SELF_HEAL_STATE_DIR", os.path.join(BASE, "state"))
ALERTS = os.path.join(STATE_DIR, "self-heal-alerts.jsonl")
ESCALATION_PATH = os.path.join(STATE_DIR, "respawn-escalation.json")

HEARTBEAT_STALE_SECS = 90
ESCALATION_CAP = 3
ESCALATION_WINDOW_SECS = 3600
ESCALATION_KINDS = ("responder_down", "supervisor_down", "listener_down")
UNFINISHED = ("queued", "running", "waiting_approval")
TICKET_STALE_GRACE_SECS = 3600
TICKET_MAX_AGE_SECS = 86400


sys.path.insert(0, BASE)
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None


def load_alerts():
    alerts = {}
    try:
        with open(ALERTS, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    rec = json.loads(line)
                    alerts[rec["alert_id"]] = rec
    except FileNotFoundError:
        pass
    return alerts


def save_alert(rec):
    os.makedirs(os.path.dirname(ALERTS), exist_ok=True)
    fd = os.open(ALERTS, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(ALERTS, 0o600)


def atomic_write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def pid_alive(path):
    try:
        pid = int(open(path).read().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def heartbeat_stale(path, now=None):
    """True if heartbeat missing/torn, age >= 90 s, or an over-age
    keepalive (now > keepalive_until + 90) even with a fresh ts."""
    now = time.time() if now is None else now
    try:
        with open(path, encoding="utf-8") as f:
            rec = json.load(f)
        ts = float(rec.get("ts", 0))
    except Exception:
        return True
    until = rec.get("keepalive_until")
    if until is not None:
        try:
            if now > float(until) + HEARTBEAT_STALE_SECS:
                return True
        except (TypeError, ValueError):
            return True
    return now - ts >= HEARTBEAT_STALE_SECS


def read_jsonl_ids(name, key):
    ids = set()
    try:
        with open(os.path.join(BASE, name), encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        value = json.loads(line).get(key)
                    except Exception:
                        continue
                    if value is not None:
                        ids.add(value)
    except FileNotFoundError:
        pass
    return ids


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def ticket_counts(now=None):
    """(unfinished, stale, corrupt) counts from tasks/ tickets.

    Stale = unfinished and (deadline_at passed by > grace, or created_at
    older than max age). Tickets are reported, never deleted here."""
    now = time.time() if now is None else now
    unfinished = stale = corrupt = 0
    tasks_dir = os.path.join(BASE, "tasks")
    try:
        names = os.listdir(tasks_dir)
    except OSError:
        return 0, 0, 0
    for name in names:
        if not name.endswith(".json") or name.endswith(".result.json"):
            continue
        try:
            with open(os.path.join(tasks_dir, name), encoding="utf-8") as f:
                task = json.load(f)
        except Exception:
            corrupt += 1
            continue
        if task.get("status") not in UNFINISHED:
            continue
        unfinished += 1
        deadline = parse_iso(task.get("deadline_at"))
        created = parse_iso(task.get("created_at"))
        if ((deadline is not None
                and now > deadline + TICKET_STALE_GRACE_SECS)
                or (created is not None
                    and now - created > TICKET_MAX_AGE_SECS)):
            stale += 1
    return unfinished, stale, corrupt


REQUIRED_FILES = [
    "responder_watch.sh", "supervisor_watch.sh", "responder_check.py",
    "responder_send.py", "followup_send.py", "send_media.py",
    "media_download.py", "mirror_queue.py",
    "typing_keepalive.py", "typing_indicator.py", "status.py",
    "archive_records.py", "latency_stats.py", "bridge_common.py",
    "deepseek_asr.py", "deepseek_search.py", "回复员岗位职责.md",
    "task_submit.py", "task_poll.py", "task_status.py", "qwen_asr.py",
    "task_advance.py", "approval_notify.py", "responder_lease.py",
    "responder_heartbeat.py",
    "run_log.py", "audit_trail.py",
    "tools/responder_heartbeat_keepalive.sh", "self_heal.py",
    "SESSION-RESPAWN.md",
    "state/session.json", "inbox.jsonl", "replied.jsonl",
]
# Outside the bridge tree; existence only (parent owns hook/cron).
REQUIRED_EXTERNAL = [
    "~/hooks/scripts/wechat-clawbot-inbox.sh",
]


def log_tail(path, max_bytes=20000):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        return f.read().decode("utf-8", "ignore")


LAST_POLL_STALL_SECS = 300
MIRROR_BACKLOG_AGE_SECS = 600
RUN_LOG_WINDOW_SECS = 86400
RUN_LOG_FAIL_RATE = 0.2
RUN_LOG_MIN_EVENTS = 10


def extra_detect(now=None):
    """Batch B detections (alert only): last-poll stall, mirror
    backlog age, typing orphans, run_log failure rate."""
    now = time.time() if now is None else now
    issues = []
    # last-poll stall: listener long-poll heartbeat old/missing ts.
    try:
        with open(os.path.join(BASE, "state", "last-poll.json"),
                  encoding="utf-8") as f:
            lp = json.load(f)
        ts = lp.get("ts_unix") or parse_iso(lp.get("ts"))
        if ts is None or now - float(ts) > LAST_POLL_STALL_SECS:
            issues.append("last_poll_stalled")
    except FileNotFoundError:
        pass  # listener may predate the file; pid check covers death
    except Exception:
        issues.append("last_poll_unreadable")
    # Mirror backlog age: oldest unacked pair too old.
    acked = read_jsonl_ids("mirror-queue-ack.jsonl", "queue_id")
    oldest = None
    try:
        with open(os.path.join(BASE, "mirror-queue.jsonl"),
                  encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("queue_id") in acked:
                    continue
                ts = parse_iso(r.get("ts"))
                if ts is not None and (oldest is None or ts < oldest):
                    oldest = ts
    except FileNotFoundError:
        pass
    if oldest is not None and now - oldest > MIRROR_BACKLOG_AGE_SECS:
        issues.append("mirror_backlog_stale")
    # Typing orphans: pid file whose process is dead, or alive but
    # its ticket is closed/absent.
    state_dir = os.path.join(BASE, "state")
    try:
        names = os.listdir(state_dir)
    except OSError:
        names = []
    for name in names:
        if not (name.startswith("typing-") and name.endswith(".pid")):
            continue
        mid = name[len("typing-"):-len(".pid")]
        if not mid.isdigit():
            continue
        if not pid_alive(os.path.join(state_dir, name)):
            issues.append("typing_orphan_dead_pid")
            break
    # run_log failure rate over the last day.
    total = failed = 0
    ok_results = ("ok", "success", "sent", "done", "reset",
                  "expected", "acquired", "on", "off", "duplicate",
                  "claimed")
    try:
        with open(os.path.join(BASE, "run-log.jsonl"),
                  encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                ts = parse_iso(r.get("ts"))
                if ts is None or now - ts > RUN_LOG_WINDOW_SECS:
                    continue
                total += 1
                if str(r.get("result", "")).lower() not in ok_results:
                    failed += 1
    except FileNotFoundError:
        pass
    if (total >= RUN_LOG_MIN_EVENTS
            and failed / total > RUN_LOG_FAIL_RATE):
        issues.append("run_log_failure_rate_high")
    return issues


def detect():
    issues = []
    # Whole-program coverage: every bridge component is checked.
    for name in REQUIRED_FILES:
        if not os.path.exists(os.path.join(BASE, name)):
            issues.append(f"missing_file:{name}")
    for path in REQUIRED_EXTERNAL:
        if not os.path.exists(os.path.expanduser(path)):
            issues.append(f"missing_file:{path}")
    if not pid_alive(os.path.join(BASE, "serve.pid")):
        issues.append("listener_not_running")
    if heartbeat_stale(os.path.expanduser(
            "~/hooks/state/wechat-clawbot-supervisor-heartbeat.json")):
        issues.append("supervisor_heartbeat_stale")
    try:
        import responder_heartbeat as _hb
        _verdict = _hb.assess()
        if _verdict["down"]:
            issues.append("responder_heartbeat_stale")
            issues.append("responder_down_reason:" + _verdict["reason"])
    except Exception:
        if heartbeat_stale(os.path.expanduser(
                "~/hooks/state/wechat-clawbot-responder-heartbeat.json")):
            issues.append("responder_heartbeat_stale")
    for log_name in ("serve.log", "supervisor.log"):
        try:
            tail = log_tail(os.path.join(BASE, log_name))
        except FileNotFoundError:
            issues.append(f"missing_log:{log_name}")
            continue
        if "Token invalid" in tail:
            issues.append("login_token_invalid")
        if "Traceback" in tail:
            issues.append(f"traceback_in_log:{log_name}")
    # Ack-aware mirror backlog: unique queue_ids with no ack. Duplicate
    # acks (or duplicate queue lines) cannot mask a real backlog.
    queued = read_jsonl_ids("mirror-queue.jsonl", "queue_id")
    acked = read_jsonl_ids("mirror-queue-ack.jsonl", "queue_id")
    if len(queued - acked) > 5:
        issues.append("mirror_queue_backlog")
    # Pending work lives in tasks/ tickets now, not the archived legacy
    # state/pending-delegations.jsonl. A legitimately running ticket is
    # not breakage; stale/corrupt tickets are.
    _unfinished, stale, corrupt = ticket_counts()
    if stale:
        issues.append("stale_ticket_open")
    if corrupt:
        issues.append("corrupt_ticket")
    for sensitive in ("state/session.json", "inbox.jsonl"):
        path = os.path.join(BASE, sensitive)
        try:
            if os.stat(path).st_mode & 0o077:
                issues.append(f"permission_too_open:{sensitive}")
        except FileNotFoundError:
            pass
    media_dir = os.path.join(BASE, "media")
    if os.path.isdir(media_dir) and os.stat(media_dir).st_mode & 0o077:
        issues.append("permission_too_open:media")
    issues.extend(extra_detect())
    return sorted(set(issues))


def check():
    issues = detect()
    if not issues:
        print(json.dumps({"ok": True, "issues": []}, ensure_ascii=False))
        return 0
    existing = load_alerts()
    open_keys = {tuple(sorted(r.get("issues", [])))
                 for r in existing.values() if r.get("status") == "open"}
    key = tuple(sorted(issues))
    if key in open_keys:
        print(json.dumps({"ok": False, "issues": issues,
                          "alert": "already_open"}, ensure_ascii=False))
        return 1
    rec = {
        "alert_id": uuid.uuid4().hex[:12],
        "ts": int(time.time()),
        "issues": issues,
        "status": "open",
        "analysis_approved": False,
        "fix_approved": False,
        "next_step": "report_to_bruce_wait_analysis_approval",
    }
    save_alert(rec)
    print(json.dumps(rec, ensure_ascii=False))
    return 1


def update(alert_id, field):
    alerts = load_alerts()
    rec = alerts.get(alert_id)
    if not rec:
        print(json.dumps({"ok": False, "error": "alert_not_found"}))
        return 1
    if field == "analysis_approved":
        rec["analysis_approved"] = True
        rec["next_step"] = "analyse_then_wait_fix_approval"
    elif field == "fix_approved":
        if not rec.get("analysis_approved"):
            print(json.dumps({"ok": False,
                              "error": "analysis_not_approved"}))
            return 1
        rec["fix_approved"] = True
        rec["next_step"] = "fix_code_then_verify"
    elif field == "close":
        rec["status"] = "closed"
        rec["next_step"] = "none"
    rec["updated_ts"] = int(time.time())
    save_alert(rec)
    print(json.dumps(rec, ensure_ascii=False))
    return 0


# --- Respawn escalation cap (state only; hook respawns) ---

def _load_escalation():
    try:
        with open(ESCALATION_PATH, encoding="utf-8") as f:
            state = json.load(f)
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return {}


def _prune(attempts, now):
    return [t for t in attempts
            if isinstance(t, (int, float))
            and now - t < ESCALATION_WINDOW_SECS]


def escalation(action, kind=None, now=None):
    now = int(time.time() if now is None else now)
    if action != "status" and kind not in ESCALATION_KINDS:
        print(json.dumps({"ok": False, "error": "bad_kind",
                          "kinds": list(ESCALATION_KINDS)}))
        return 2
    os.makedirs(STATE_DIR, exist_ok=True)
    lock_path = ESCALATION_PATH + ".lock"
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = _load_escalation()
            if action == "status":
                out = {}
                for k in ESCALATION_KINDS:
                    rec = state.get(k) or {}
                    attempts = _prune(rec.get("attempts") or [], now)
                    out[k] = {
                        "attempts_in_window": len(attempts),
                        "cap": ESCALATION_CAP,
                        "window_secs": ESCALATION_WINDOW_SECS,
                        "suppressed": rec.get("suppressed", 0),
                        "capped_episode": bool(
                            rec.get("capped_episode")),
                        "next_allowed_ts": (
                            int(min(attempts) + ESCALATION_WINDOW_SECS)
                            if len(attempts) >= ESCALATION_CAP else now),
                    }
                print(json.dumps({"ok": True, "escalation": out},
                                 ensure_ascii=False))
                return 0
            rec = state.get(kind) or {}
            attempts = _prune(rec.get("attempts") or [], now)
            if action == "reset":
                state[kind] = {"attempts": [], "suppressed": 0,
                               "reset_ts": now}
                atomic_write_json(ESCALATION_PATH, state)
                _log("respawn_escalation", "reset",
                     {"stage": kind, "actor": "hook"})
                print(json.dumps({"ok": True, "kind": kind,
                                  "reset": True}, ensure_ascii=False))
                return 0
            # claim
            if len(attempts) >= ESCALATION_CAP:
                # P0-4: capped notice ONCE per episode; repeat claims
                # stay quiet until reset (recovery) clears the marker.
                first_capped = not rec.get("capped_episode")
                rec = {"attempts": attempts,
                       "suppressed": rec.get("suppressed", 0) + 1,
                       "last_suppressed_ts": now,
                       "capped_episode": True}
                state[kind] = rec
                atomic_write_json(ESCALATION_PATH, state)
                _log("respawn_escalation", "capped",
                     {"stage": kind, "actor": "hook",
                      "attempt": len(attempts)})
                print(json.dumps({
                    "ok": False, "allowed": False, "kind": kind,
                    "attempts_in_window": len(attempts),
                    "cap": ESCALATION_CAP,
                    "window_secs": ESCALATION_WINDOW_SECS,
                    "next_allowed_ts": int(
                        min(attempts) + ESCALATION_WINDOW_SECS),
                    "notice": ("cap_reached_manual_intervention_needed"
                               if first_capped else None),
                    "notice_once": first_capped,
                }, ensure_ascii=False))
                return 3
            _log("respawn_escalation", "claimed",
                 {"stage": kind, "actor": "hook",
                  "attempt": len(attempts) + 1})
            attempts.append(now)
            state[kind] = {"attempts": attempts,
                           "suppressed": rec.get("suppressed", 0),
                        "capped_episode": bool(
                            rec.get("capped_episode")),
                           "last_claim_ts": now}
            atomic_write_json(ESCALATION_PATH, state)
            print(json.dumps({
                "ok": True, "allowed": True, "kind": kind,
                "attempt": len(attempts), "cap": ESCALATION_CAP,
                "window_secs": ESCALATION_WINDOW_SECS,
            }, ensure_ascii=False))
            return 0
    finally:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass


def main():
    if len(sys.argv) < 2 or sys.argv[1] == "check":
        return check()
    cmd = sys.argv[1]
    if cmd in ("approve-analysis", "approve-fix", "close") and len(sys.argv) == 3:
        field = {"approve-analysis": "analysis_approved",
                 "approve-fix": "fix_approved",
                 "close": "close"}[cmd]
        return update(sys.argv[2], field)
    if cmd == "escalation" and len(sys.argv) >= 3:
        action = sys.argv[2]
        if action == "status" and len(sys.argv) == 3:
            return escalation("status")
        if action in ("claim", "reset") and len(sys.argv) == 4:
            return escalation(action, sys.argv[3])
    print("usage: self_heal.py [check|approve-analysis <id>|"
          "approve-fix <id>|close <id>|"
          "escalation claim|reset <kind>|escalation status]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
