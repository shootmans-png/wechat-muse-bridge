#!/usr/bin/env python3
"""Scan the unified task registry (tasks/) and report what needs the
responder (framework tuning P0-1, Bruce confirmed 2026-12-12).

  task_poll.py                     # one JSON object: events + counts
  task_poll.py ack <task_id> <type>  # acknowledge one event type
  task_poll.py ack <task_id> all

Ack semantics (fixes "seen marked before action, crash loses the
event"): poll only records last_reported_at; an un-acked event is
re-reported after WECHAT_TASK_POLL_REPEAT_SECS (default 60 s) until
acked. The responder acks AFTER acting (reported/closed etc. are
checked in via task_advance.py, which also suppresses the event).

Events: new_progress, new_result, result_unreported (result_ready or
result file >2 min with no reported check-in -- "ball in our court"),
waiting_approval, approval_stale (waiting >5 min), timeout
(deadline passed, still unfinished), heartbeat_stale.
Read-only on tickets. No network, no secrets in logs.
Env: WECHAT_TASKS_DIR / WECHAT_TASK_POLL_SEEN (tests).
"""
import json
import os
import sys
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
TASKS_DIR = os.environ.get("WECHAT_TASKS_DIR") or os.path.join(BASE, "tasks")
SEEN_PATH = (os.environ.get("WECHAT_TASK_POLL_SEEN")
             or os.path.join(BASE, "state", "task_poll_seen.json"))
REPEAT_SECS = int(os.environ.get("WECHAT_TASK_POLL_REPEAT_SECS") or 60)
RESULT_UNREPORTED_SECS = int(
    os.environ.get("WECHAT_RESULT_UNREPORTED_SECS") or 120)
APPROVAL_STALE_SECS = int(os.environ.get("WECHAT_APPROVAL_STALE_SECS") or 300)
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


def _emit(events, mark, now, event):
    """Append event unless acked or reported <REPEAT_SECS ago."""
    key = event["type"]
    acked = mark.get("acked") or {}
    if key in acked:
        return
    last = mark.get("reported_at") or {}
    last_ts = last.get(key)
    if last_ts and (now.timestamp() - float(last_ts)) < REPEAT_SECS:
        return
    event = dict(event)
    event["event_id"] = "%s:%s" % (event["task_id"], key)
    events.append(event)
    last[key] = now.timestamp()
    mark["reported_at"] = last


def ack(task_id, event_type):
    seen = _load_seen()
    mark = seen.setdefault(task_id, {})
    acked = mark.setdefault("acked", {})
    if event_type == "all":
        for key in list((mark.get("reported_at") or {}).keys()):
            acked[key] = True
        # Progress ack = current line count.
        mark["progress_lines"] = len(_progress_lines(task_id))
    else:
        acked[event_type] = True
        if event_type == "new_progress":
            mark["progress_lines"] = len(_progress_lines(task_id))
    _save_seen(seen)
    return {"ok": True, "task_id": task_id, "acked": event_type}


def poll(now=None):
    # Keep registry reads on the same dir this module was pointed at
    # (tests redirect TASKS_DIR; production both are tasks/).
    task_submit.TASKS_DIR = TASKS_DIR
    now = now or datetime.now(timezone.utc)
    seen = _load_seen()
    events = []
    unfinished = 0
    for task in task_submit.list_tasks():
        task_id = task.get("task_id")
        if not task_id:
            continue
        status = task.get("status")
        stage = task.get("stage")
        stage_at = task.get("stage_at") or {}
        if status in task_submit.UNFINISHED:
            unfinished += 1
        mark = seen.setdefault(task_id, {})
        acked = mark.setdefault("acked", {})
        # A stage check-in past an event acks it implicitly.
        if "reported" in stage_at or stage == "closed":
            acked["new_result"] = True
            acked["result_unreported"] = True
        if status != "waiting_approval":
            acked.pop("waiting_approval", None)
            acked.pop("approval_stale", None)
            (mark.get("reported_at") or {}).pop("waiting_approval", None)
            (mark.get("reported_at") or {}).pop("approval_stale", None)
        # New progress lines (ack advances the count; un-acked repeats
        # are backoff-limited by _emit).
        lines = _progress_lines(task_id)
        seen_count = int(mark.get("progress_lines", 0))
        if status in task_submit.UNFINISHED and len(lines) > seen_count:
            latest = lines[-1]
            _emit(events, mark, now,
                  {"type": "new_progress", "task_id": task_id,
                   "stage": latest.get("stage"), "pct": latest.get("pct"),
                   "new_lines": len(lines) - seen_count})
        # Result file / result_ready stage.
        result = _result(task_id)
        if result is not None and status in task_submit.UNFINISHED:
            _emit(events, mark, now,
                  {"type": "new_result", "task_id": task_id,
                   "status": result.get("status"),
                   "summary": (result.get("summary") or "")[:200]})
        ready_at = _parse_ts(stage_at.get("result_ready"))
        if ready_at is None and result is not None:
            try:
                ready_at = datetime.fromtimestamp(
                    os.path.getmtime(os.path.join(
                        TASKS_DIR, task_id + ".result.json")),
                    tz=timezone.utc)
            except OSError:
                ready_at = None
        if (status in task_submit.UNFINISHED and ready_at is not None
                and "reported" not in stage_at
                and (now - ready_at).total_seconds()
                > RESULT_UNREPORTED_SECS):
            _emit(events, mark, now,
                  {"type": "result_unreported", "task_id": task_id,
                   "waiting_minutes": int(
                       (now - ready_at).total_seconds() // 60)})
        # Waiting approval + stale approval.
        if status == "waiting_approval":
            _emit(events, mark, now,
                  {"type": "waiting_approval", "task_id": task_id,
                   "approval_what": task.get("approval_what")
                   or (result or {}).get("approval_what"),
                   "notified": bool(task.get("approval_notified_at"))})
            since = _parse_ts(stage_at.get("waiting_approval"))
            if since is not None and (now - since).total_seconds() \
                    > APPROVAL_STALE_SECS:
                _emit(events, mark, now,
                      {"type": "approval_stale", "task_id": task_id,
                       "waiting_minutes": int(
                           (now - since).total_seconds() // 60)})
        # Timeout (any unfinished stage past deadline).
        deadline = _parse_ts(task.get("deadline_at"))
        if (status in task_submit.UNFINISHED and deadline is not None
                and now > deadline):
            _emit(events, mark, now,
                  {"type": "timeout", "task_id": task_id,
                   "stage": stage,
                   "overdue_minutes": int(
                       (now - deadline).total_seconds() // 60)})
        # Executor heartbeat stale.
        if status == "running" and stage in (None, "queued", "dispatched", "running"):
            hb = _parse_ts(task.get("last_heartbeat"))
            started = _parse_ts(task.get("started_at"))
            ref = hb or started
            if ref is not None and (now - ref).total_seconds() \
                    > HEARTBEAT_STALE_SECS:
                _emit(events, mark, now,
                      {"type": "heartbeat_stale", "task_id": task_id,
                       "stale_minutes": int(
                           (now - ref).total_seconds() // 60)})
    _save_seen(seen)
    return {"events": events, "unfinished": unfinished,
            "checked_at": now.replace(microsecond=0).isoformat().replace("+00:00", "Z")}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 3 and argv[0] == "ack":
        print(json.dumps(ack(argv[1], argv[2]), ensure_ascii=False))
        return 0
    print(json.dumps(poll(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
