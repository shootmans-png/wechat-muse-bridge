#!/usr/bin/env python3
"""Task-ticket queue for the WeChat coordinator refactor (the operator 2026-12-12).
The tasks/ directory is the queue: tickets with status queued / running /
waiting_approval are unfinished.

  pending.py add <description>   # creates a ticket, prints task_id
  pending.py list                # unfinished tickets, one per line
  pending.py done <task_id>      # marks the ticket done (coordinator
                                 # confirms the WeChat reply was sent)
  pending.py migrate             # one-off: move legacy
                                 # state/pending-delegations.jsonl
                                 # entries into tasks/, then archive it

Old add/list/done commands keep working; the storage moved from the
jsonl file to tasks/*.json. Legacy entries have no message_id, so
migration creates wx-legacy-<old id>-<4 hex> tickets with
message_id null and records the origin in context.
"""
import json
import os
import secrets
import shutil
import sys
import uuid
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
TASKS_DIR = os.path.join(BASE, "tasks")
LEGACY_PATH = os.path.join(BASE, "state", "pending-delegations.jsonl")
MIGRATION_MARK = os.path.join(BASE, "state", "task-migration.json")

sys.path.insert(0, BASE)
import task_submit  # noqa: E402


def _load_legacy():
    out = []
    try:
        with open(LEGACY_PATH, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return out


def _set_status(task_id, status):
    for task in task_submit.list_tasks():
        if task.get("task_id") == task_id or str(task.get("message_id")) == str(task_id):
            task["status"] = status
            task_submit.atomic_write_json(
                os.path.join(TASKS_DIR, task["task_id"] + ".json"), task)
            return True
    return False


def migrate():
    legacy = _load_legacy()
    try:
        with open(MIGRATION_MARK, encoding="utf-8") as f:
            done_ids = set(json.load(f).get("migrated_ids", []))
    except Exception:
        done_ids = set()
    created = []
    for rec in legacy:
        old_id = rec.get("id")
        if not old_id or old_id in done_ids:
            continue
        task_id = "wx-legacy-%s-%s" % (old_id, secrets.token_hex(2))
        task = {
            "task_id": task_id,
            "message_id": None,
            "kind": "text",
            "original_text": rec.get("desc", ""),
            "media_path": None,
            "received_at": rec.get("ts", ""),
            "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "status": "queued",
            "attempt": 1,
            "max_attempts": 2,
            "timeout_secs": 1800,
            "deadline_at": "",
            "context": {"recent_relevant": "Migrated from legacy state/pending-delegations.jsonl entry %s; no message_id in legacy format." % old_id,
                        "files": []},
            "reply_hint": "short",
            "urgent": False,
            "started_at": None,
            "executor": None,
            "last_heartbeat": None,
        }
        task_submit.atomic_write_json(os.path.join(TASKS_DIR, task_id + ".json"), task)
        done_ids.add(old_id)
        created.append(task_id)
    if created or legacy:
        # Archive the legacy file once; keep a marker so re-runs are no-ops.
        archive_dir = os.path.join(BASE, "archive")
        os.makedirs(archive_dir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive_path = os.path.join(archive_dir, "pending-delegations-%s.jsonl" % stamp)
        try:
            shutil.move(LEGACY_PATH, archive_path)
            os.chmod(archive_path, 0o600)
        except FileNotFoundError:
            archive_path = "(already archived)"
        task_submit.atomic_write_json(
            MIGRATION_MARK,
            {"migrated_ids": sorted(done_ids), "archived_to": archive_path,
             "migrated_at": datetime.now(timezone.utc).isoformat()})
    return created


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "add":
        desc = " ".join(sys.argv[2:])
        if not desc:
            print("FAIL usage"); return 1
        # Old pending add had no message_id; mint one so the ticket
        # keeps the wx-<message_id>-<hex> shape.
        message_id = "manual-" + uuid.uuid4().hex[:8]
        result = task_submit.submit(message_id, desc, kind="text")
        print(result["task_id"])
    elif cmd == "list":
        tasks = [t for t in task_submit.list_tasks()
                 if t.get("status") in task_submit.UNFINISHED]
        if not tasks:
            print("NONE")
        for t in tasks:
            print(t.get("task_id"), t.get("status"),
                  (t.get("original_text") or "")[:80])
    elif cmd == "done" and len(sys.argv) > 2:
        if _set_status(sys.argv[2], "done"):
            print("DONE")
        else:
            print("FAIL not-found"); return 1
    elif cmd == "migrate":
        created = migrate()
        for task_id in created:
            print(task_id)
        if not created:
            print("NONE")
    else:
        print("FAIL usage"); return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
