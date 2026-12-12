#!/usr/bin/env python3
"""Scan ~/workspace/wechat-bridge/tasks/ and report state changes for
the coordinator's pending_check wake (every ~20s).

  task_poll.py   # prints one JSON object to stdout

Events (each reported once, tracked in state/task_poll_seen.json):
  new_progress      main session appended a progress line
  new_result        <task_id>.result.json appeared
  waiting_approval  task status is waiting_approval
  timeout           deadline_at passed, status still queued/running
  heartbeat_stale   status running, last_heartbeat > 10 min old
Read-only on task tickets (only the seen-state file is written).
No network, no secrets in logs.
"""
import json
import os
import sys
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
TASKS_DIR = os.path.join(BASE, "tasks")
SEEN_PATH = os.path.join(BASE, "state", "task_poll_seen.json")
HEARTBEAT_STALE_SECS = 600

sys.path.insert(0, BASE)
import task_submit  # noqa: E402


def _parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def _load_seen():
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_seen(seen):
    os.makedirs(os.path.dirname(SEEN_PATH), exist_ok=True)
    tmp = SEEN_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False)
    os.replace(tmp, SEEN_PATH)
    os.chmod(SEEN_PATH, 0o600)


def _progress_lines(task_id):
    path = os.path.join(TASKS_DIR, task_id + ".progress.jsonl")
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []
    except Exception:
        return []


def _result(task_id):
    path = os.path.join(TASKS_DIR, task_id + ".result.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def poll(now=None):
    now = now or datetime.now(timezone.utc)
    seen = _load_seen()
    events = []
    unfinished = 0
    for task in task_submit.list_tasks():
        task_id = task.get("task_id")
        if not task_id:
            continue
        status = task.get("status")
        if status in task_submit.UNFINISHED:
            unfinished += 1
        mark = seen.setdefault(task_id, {})
        # New progress lines.
        lines = _progress_lines(task_id)
        seen_count = int(mark.get("progress_lines", 0))
        if len(lines) > seen_count:
            latest = lines[-1]
            events.append({"type": "new_progress", "task_id": task_id,
                           "stage": latest.get("stage"),
                           "pct": latest.get("pct"),
                           "new_lines": len(lines) - seen_count})
            mark["progress_lines"] = len(lines)
        # New result file.
        result = _result(task_id)
        if result is not None and not mark.get("result_seen"):
            events.append({"type": "new_result", "task_id": task_id,
                           "status": result.get("status"),
                           "summary": (result.get("summary") or "")[:200]})
            mark["result_seen"] = True
        # Waiting approval (report once per entry into the state).
        if status == "waiting_approval" and not mark.get("approval_seen"):
            events.append({"type": "waiting_approval", "task_id": task_id,
                           "approval_what": (result or {}).get("approval_what")})
            mark["approval_seen"] = True
        if status != "waiting_approval":
            mark.pop("approval_seen", None)
        # Timeout.
        deadline = _parse_ts(task.get("deadline_at"))
        if (status in ("queued", "running") and deadline is not None
                and now > deadline and not mark.get("timeout_seen")):
            overdue = int((now - deadline).total_seconds() // 60)
            events.append({"type": "timeout", "task_id": task_id,
                           "overdue_minutes": overdue})
            mark["timeout_seen"] = True
        # Main-session heartbeat stale.
        if status == "running":
            hb = _parse_ts(task.get("last_heartbeat"))
            started = _parse_ts(task.get("started_at"))
            ref = hb or started
            if ref is not None and (now - ref).total_seconds() > HEARTBEAT_STALE_SECS \
                    and not mark.get("heartbeat_stale_seen"):
                events.append({"type": "heartbeat_stale", "task_id": task_id,
                               "stale_minutes": int((now - ref).total_seconds() // 60)})
                mark["heartbeat_stale_seen"] = True
            elif ref is not None and (now - ref).total_seconds() <= HEARTBEAT_STALE_SECS:
                mark.pop("heartbeat_stale_seen", None)
    _save_seen(seen)
    return {"events": events, "unfinished": unfinished,
            "checked_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z")}


def main():
    print(json.dumps(poll(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
