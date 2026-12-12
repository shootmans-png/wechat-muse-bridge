#!/usr/bin/env python3
"""Unified task registry for ALL delegated WeChat work (framework
tuning P0-1, Bruce confirmed 2026-12-12; extends the 2026-12-12
handover tickets -- direct-answer model unchanged, ordinary direct
answers need no ticket).

  task_submit.py submit --message-id <id> --text <verbatim original>
      --executor subagent|main|responder [--label <short-label>]
      [--media <path>] [--kind text|voice|image|file|video]
      [--urgent] [--timeout-secs N] [--reply-hint short|detailed]

No ticket, no dispatch: sub-agent / main-session / own long work is
registered BEFORE dispatch; the executor writes
<task_id>.result.json; stages are checked in with task_advance.py
(dispatched/running/result_ready/verified/reported/typing_off/closed;
closed refuses until reported+typing_off are checked in).

Creates tasks/<task_id>.json atomically (0600), task_id
wx-<message_id>-<4 hex>. Dedup (flock-guarded): main/responder
tickets dedup by message_id (legacy behaviour); subagent tickets
dedup by (message_id, label) so parallel sub-agents on one message
each get a ticket, and re-submitting the same labelled dispatch
returns the existing ticket. original_text verbatim, never rewritten.
Batch D (2026-12-12) rule fields: --require-triple-search and/or
--require-score mark the ticket as needing the three-source search
record / difficulty+importance scores; task_advance fills them
(--triple-search-done, --score D,I) and closed refuses while a
required field is empty. Legacy/unflagged tickets are unaffected.
Env: WECHAT_TASKS_DIR overrides tasks/ (tests).
"""
import argparse
import fcntl
import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
TASKS_DIR = os.environ.get("WECHAT_TASKS_DIR") or os.path.join(BASE, "tasks")
sys.path.insert(0, BASE)
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None
EXECUTORS = ("subagent", "main", "responder")

UNFINISHED = ("queued", "running", "waiting_approval")


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _message_id_value(raw):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return raw


def list_tasks():
    out = []
    try:
        names = sorted(os.listdir(TASKS_DIR))
    except FileNotFoundError:
        return out
    for name in names:
        if not name.endswith(".json") or name.endswith(".result.json"):
            continue
        path = os.path.join(TASKS_DIR, name)
        try:
            with open(path, encoding="utf-8") as f:
                out.append(json.load(f))
        except Exception:
            continue
    return out


def load_task(task_id):
    path = os.path.join(TASKS_DIR, str(task_id) + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_task(task):
    atomic_write_json(
        os.path.join(TASKS_DIR, str(task["task_id"]) + ".json"), task)


def find_by_message_id(message_id):
    for task in list_tasks():
        if task.get("message_id") is not None and task.get("message_id") == message_id:
            return task
    return None


def atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def submit(message_id_raw, text, kind="text", media=None, urgent=False,
           timeout_secs=1800, reply_hint="short", received_at=None,
           executor="main", label=None, require_triple_search=False,
           require_score=False):
    if executor not in EXECUTORS:
        raise ValueError("bad executor: %r" % (executor,))
    message_id = _message_id_value(message_id_raw)
    os.makedirs(TASKS_DIR, exist_ok=True)
    # flock around dedup-check + create: two concurrent submits for the
    # same dispatch cannot both create (registry integrity).
    lock_fd = os.open(os.path.join(TASKS_DIR, ".submit.lock"),
                      os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        with os.fdopen(lock_fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for task in list_tasks():
                if task.get("message_id") != message_id:
                    continue
                if executor == "subagent":
                    if (task.get("executor") == "subagent" and label
                            and task.get("label") == label
                            and task.get("status") in UNFINISHED):
                        _log("task_stage", "duplicate",
                             {"message_id": message_id,
                              "task_id": task["task_id"],
                              "stage": task.get("stage") or "queued",
                              "actor": executor})
                        return {"task_id": task["task_id"],
                                "duplicate": True,
                                "status": task.get("status"),
                                "stage": task.get("stage")}
                elif task.get("executor") in (None, "main", "responder"):
                    _log("task_stage", "duplicate",
                         {"message_id": message_id,
                          "task_id": task["task_id"],
                          "stage": task.get("stage") or "queued",
                          "actor": executor})
                    return {"task_id": task["task_id"], "duplicate": True,
                            "status": task.get("status"),
                            "stage": task.get("stage")}
            suffix = secrets.token_hex(2)
            task_id = "wx-%s-%s" % (message_id_raw, suffix)
            created = _now()
            received = received_at or _iso(created)
            task = {
                "task_id": task_id,
                "message_id": message_id,
                "kind": kind,
                "original_text": text,
                "media_path": media,
                "received_at": received,
                "created_at": _iso(created),
                "status": "queued",
                "stage": "queued",
                "stage_at": {"queued": _iso(created)},
                "executor": executor,
                "label": label,
                "attempt": 1,
                "max_attempts": 2,
                "timeout_secs": int(timeout_secs),
                "deadline_at": _iso(
                    created + timedelta(seconds=int(timeout_secs))),
                "context": {"recent_relevant": "", "files": []},
                "reply_hint": reply_hint,
                "urgent": bool(urgent),
                "started_at": None,
                "last_heartbeat": None,
                "approval_what": None,
                "approval_notified_at": None,
                "triple_search": {
                    "required": bool(require_triple_search),
                    "done": None, "sources": []},
                "score": {"required": bool(require_score),
                          "difficulty": None, "importance": None},
            }
            atomic_write_json(os.path.join(TASKS_DIR, task_id + ".json"),
                              task)
            _log("task_stage", "ok",
                 {"message_id": message_id, "task_id": task_id,
                  "stage": "queued", "actor": executor, "kind": kind})
            return {"task_id": task_id, "duplicate": False,
                    "status": "queued", "stage": "queued",
                    "executor": executor}
    finally:
        try:
            os.chmod(os.path.join(TASKS_DIR, ".submit.lock"), 0o600)
        except OSError:
            pass


def main(argv=None):
    p = argparse.ArgumentParser(description="Create a WeChat task ticket.")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("submit")
    s.add_argument("--message-id", required=True)
    s.add_argument("--text", required=True)
    s.add_argument("--media", default=None)
    s.add_argument("--kind", default="text",
                   choices=["text", "voice", "image", "file", "video"])
    s.add_argument("--urgent", action="store_true")
    s.add_argument("--timeout-secs", type=int, default=1800)
    s.add_argument("--reply-hint", default="short",
                   choices=["short", "detailed"])
    s.add_argument("--received-at", default=None)
    s.add_argument("--executor", default="main", choices=list(EXECUTORS))
    s.add_argument("--label", default=None,
                   help="short dispatch label; subagent dedup key")
    s.add_argument("--require-triple-search", action="store_true",
                   help="close gate: three-source search record")
    s.add_argument("--require-score", action="store_true",
                   help="close gate: difficulty/importance scores")
    args = p.parse_args(argv)
    if args.cmd != "submit":
        p.print_usage(sys.stderr)
        return 1
    result = submit(args.message_id, args.text, kind=args.kind,
                    media=args.media, urgent=args.urgent,
                    timeout_secs=args.timeout_secs,
                    reply_hint=args.reply_hint,
                    received_at=args.received_at,
                    executor=args.executor, label=args.label,
                    require_triple_search=args.require_triple_search,
                    require_score=args.require_score)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
