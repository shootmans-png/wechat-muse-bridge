#!/usr/bin/env python3
"""Self-healing gate for the WeChat bridge (the operator, 2026-12-09).

Mechanism:
- The program may automatically DETECT problems and record an alert.
- It must NOT analyse or fix code until the operator approves each step.
- Approval is recorded explicitly:
    self_heal.py approve-analysis <alert_id>
    self_heal.py approve-fix <alert_id>
    self_heal.py close <alert_id>
- Detection only writes state/self-heal-alerts.jsonl; it never edits code,
  config, or processes.
"""
import json
import os
import sys
import time
import uuid

BASE = os.path.expanduser("~/workspace/wechat-bridge")
ALERTS = os.path.join(BASE, "state", "self-heal-alerts.jsonl")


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


def pid_alive(path):
    try:
        pid = int(open(path).read().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def heartbeat_age(path):
    try:
        return int(time.time() - json.load(open(path)).get("ts", 0))
    except Exception:
        return None


def count_lines(name):
    try:
        with open(os.path.join(BASE, name), encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except FileNotFoundError:
        return 0


REQUIRED_FILES = [
    "responder_watch.sh", "supervisor_watch.sh", "responder_check.py",
    "responder_send.py", "followup_send.py", "send_media.py",
    "media_download.py", "mirror_queue.py", "pending.py",
    "typing_keepalive.py", "typing_indicator.py", "status.py",
    "archive_records.py", "latency_stats.py", "bridge_common.py",
    "deepseek_asr.py", "deepseek_search.py", "回复员岗位职责.md",
    "state/session.json", "inbox.jsonl", "replied.jsonl",
]


def detect():
    issues = []
    # Whole-program coverage: every bridge component is checked.
    for name in REQUIRED_FILES:
        if not os.path.exists(os.path.join(BASE, name)):
            issues.append(f"missing_file:{name}")
    if not pid_alive(os.path.join(BASE, "serve.pid")):
        issues.append("listener_not_running")
    sup = heartbeat_age(os.path.expanduser(
        "~/hooks/state/wechat-clawbot-supervisor-heartbeat.json"))
    if sup is None or sup >= 60:
        issues.append("supervisor_heartbeat_stale")
    resp = heartbeat_age(os.path.expanduser(
        "~/hooks/state/wechat-clawbot-responder-heartbeat.json"))
    if resp is None or resp >= 660:
        issues.append("responder_heartbeat_stale")
    for log_name in ("serve.log", "supervisor.log"):
        try:
            tail = open(os.path.join(BASE, log_name), encoding="utf-8",
                        errors="ignore").read()[-20000:]
        except FileNotFoundError:
            issues.append(f"missing_log:{log_name}")
            continue
        if "Token invalid" in tail:
            issues.append("login_token_invalid")
        if "Traceback" in tail:
            issues.append(f"traceback_in_log:{log_name}")
    if count_lines("mirror-queue.jsonl") > count_lines(
            "mirror-queue-ack.jsonl") + 5:
        issues.append("mirror_queue_backlog")
    if count_lines("state/pending-delegations.jsonl") > 0:
        issues.append("pending_delegation_open")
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
        "next_step": "report_to_operator_wait_analysis_approval",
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


def main():
    if len(sys.argv) < 2 or sys.argv[1] == "check":
        return check()
    cmd = sys.argv[1]
    if cmd in ("approve-analysis", "approve-fix", "close") and len(sys.argv) == 3:
        field = {"approve-analysis": "analysis_approved",
                 "approve-fix": "fix_approved",
                 "close": "close"}[cmd]
        return update(sys.argv[2], field)
    print("usage: self_heal.py [check|approve-analysis <id>|"
          "approve-fix <id>|close <id>]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
