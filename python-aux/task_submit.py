#!/usr/bin/env python3
"""Task ticket submission for the WeChat responder -> main-session
coordinator refactor (the operator 2026-12-12).

  task_submit.py submit --message-id <id> --text <verbatim original>
      [--media <path>] [--kind text|voice|image|file|video]
      [--urgent] [--timeout-secs N] [--reply-hint short|detailed]

Creates ~/workspace/wechat-bridge/tasks/<task_id>.json atomically
(write .tmp + os.replace, mode 0600). task_id is
wx-<message_id>-<4 hex>. Dedup: if a ticket already exists for the
same message_id, the existing task_id is returned and nothing is
rebuilt or re-notified. original_text is copied verbatim, never
rewritten or summarised. No network, no secrets in logs.
"""
import argparse
import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
TASKS_DIR = os.path.join(BASE, "tasks")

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
           timeout_secs=1800, reply_hint="short", received_at=None):
    message_id = _message_id_value(message_id_raw)
    existing = find_by_message_id(message_id)
    if existing is not None:
        return {"task_id": existing["task_id"], "duplicate": True,
                "status": existing.get("status")}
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
        "attempt": 1,
        "max_attempts": 2,
        "timeout_secs": int(timeout_secs),
        "deadline_at": _iso(created + timedelta(seconds=int(timeout_secs))),
        "context": {"recent_relevant": "", "files": []},
        "reply_hint": reply_hint,
        "urgent": bool(urgent),
        "started_at": None,
        "executor": None,
        "last_heartbeat": None,
    }
    atomic_write_json(os.path.join(TASKS_DIR, task_id + ".json"), task)
    return {"task_id": task_id, "duplicate": False, "status": "queued"}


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
    args = p.parse_args(argv)
    if args.cmd != "submit":
        p.print_usage(sys.stderr)
        return 1
    result = submit(args.message_id, args.text, kind=args.kind,
                    media=args.media, urgent=args.urgent,
                    timeout_secs=args.timeout_secs,
                    reply_hint=args.reply_hint,
                    received_at=args.received_at)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
