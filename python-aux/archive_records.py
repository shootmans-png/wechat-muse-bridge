#!/usr/bin/env python3
"""Archive records older than 30 days into archive/ (cleanup batch
C expanded the set): inbox/replied, mirror-queue + ack, run-log;
done task tickets older than 30 days move to archive/tasks/; media
files older than 30 days move to archive/media/. Archived records
are retained, never deleted. Run by the weekly maintenance cron.
Prints counts only.

context_token retention (batch C): tokens live in the live inbox
only while a reply is still possible; when an inbox record is
archived its context_token (and any nested copy) is redacted in the
archived copy, so no token is retained past the 30-day window.

Race fix (audit step 9, 2026-12-12): the listener may append to
inbox.jsonl while archiving. The old version rewrote the live file via
os.replace, so appends landing on the old inode in that window were
lost. Now:
  1. Hold an open fd on the live file and note the byte offset read.
  2. Write kept lines to a 0600 tmp file, fsync, os.replace.
  3. Re-read the held fd past the offset: anything appended to the old
     inode during the window is appended to the new live file
     (0600, fsync), so no append is lost. New appends after the
     replace go to the new file directly.
Archive dir is 0700 and archive files 0600 (archived inbox lines carry
context tokens). Note: shrinking the live files invalidates
check-state byte offsets; responder_check.py already recovers by
re-scanning when size < offset.
"""
import json
import os
import shutil
import time
from datetime import datetime, timezone, timedelta

BASE = os.path.expanduser("~/workspace/wechat-bridge")
RETENTION_DAYS = 30


def _append_0600(path, lines):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.writelines(lines)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, 0o600)


def _redact(obj):
    if isinstance(obj, dict):
        return {k: ("<redacted>" if "context_token" in k.lower()
                    or k.lower() in ("token", "secret")
                    else _redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def _redacted_line(record):
    return json.dumps(_redact(record), ensure_ascii=False) + "\n"


def split(name, ts_key, base=None, cutoff=None):
    """Move records older than cutoff from <base>/<name> to
    <base>/archive/<name>. Returns number archived."""
    base = base or BASE
    cutoff = cutoff or (datetime.now(timezone.utc)
                        - timedelta(days=RETENTION_DAYS))
    path = os.path.join(base, name)
    if not os.path.exists(path):
        return 0
    # Hold the inode open so late appends to it stay readable after
    # the replace (step 3 of the race fix).
    fd = os.open(path, os.O_RDONLY)
    try:
        with os.fdopen(os.dup(fd), "r", encoding="utf-8") as f:
            raw = f.read()
        offset = len(raw.encode("utf-8"))
        keep, old = [], []
        for line in raw.splitlines(keepends=True):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                ts = r.get(ts_key) or r.get("received_at") or r.get("ts") or ""
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if dt < cutoff:
                    old.append(_redacted_line(r) if name == "inbox.jsonl"
                               else (line if line.endswith("\n")
                                     else line + "\n"))
                else:
                    keep.append(line if line.endswith("\n")
                                else line + "\n")
            except Exception:
                keep.append(line if line.endswith("\n") else line + "\n")
        if not old:
            return 0
        archive_dir = os.path.join(base, "archive")
        os.makedirs(archive_dir, exist_ok=True)
        os.chmod(archive_dir, 0o700)
        _append_0600(os.path.join(archive_dir, name), old)
        tmp = path + ".tmp"
        tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(tfd, "w", encoding="utf-8") as f:
            f.writelines(keep)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        # Recover anything appended to the old inode while we worked.
        size = os.fstat(fd).st_size
        if size > offset:
            late = os.pread(fd, size - offset,
                            offset).decode("utf-8", "replace")
            late_lines = [ln if ln.endswith("\n") else ln + "\n"
                          for ln in late.splitlines(keepends=True)
                          if ln.strip()]
            if late_lines:
                _append_0600(path, late_lines)
        return len(old)
    finally:
        os.close(fd)


def archive_tasks(base=None, cutoff=None):
    """Move done tickets (ticket+result+progress) older than cutoff
    to archive/tasks/. Unfinished tickets never move."""
    base = base or BASE
    cutoff = cutoff or (datetime.now(timezone.utc)
                        - timedelta(days=RETENTION_DAYS))
    tasks_dir = os.path.join(base, "tasks")
    moved = 0
    try:
        names = os.listdir(tasks_dir)
    except OSError:
        return 0
    dest_dir = os.path.join(base, "archive", "tasks")
    for name in names:
        if not name.endswith(".json") or name.endswith(".result.json"):
            continue
        path = os.path.join(tasks_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                task = json.load(f)
            created = datetime.fromisoformat(
                str(task.get("created_at") or "").replace("Z", "+00:00"))
        except Exception:
            continue
        if task.get("status") != "done" or created >= cutoff:
            continue
        os.makedirs(dest_dir, exist_ok=True)
        os.chmod(os.path.join(base, "archive"), 0o700)
        os.chmod(dest_dir, 0o700)
        stem = name[:-5]
        for suffix in (".json", ".result.json", ".progress.jsonl"):
            src = os.path.join(tasks_dir, stem + suffix)
            if os.path.exists(src):
                shutil.move(src, os.path.join(dest_dir, stem + suffix))
                os.chmod(os.path.join(dest_dir, stem + suffix), 0o600)
        moved += 1
    return moved


def archive_media(base=None, max_age_days=RETENTION_DAYS, now=None):
    """Move media files older than max_age_days to archive/media/.
    Files only, one level; never deletes."""
    base = base or BASE
    now = time.time() if now is None else now
    media_dir = os.path.join(base, "media")
    moved = 0
    try:
        names = os.listdir(media_dir)
    except OSError:
        return 0
    dest_dir = os.path.join(base, "archive", "media")
    for name in names:
        path = os.path.join(media_dir, name)
        try:
            if not os.path.isfile(path):
                continue
            if now - os.path.getmtime(path) <= max_age_days * 86400:
                continue
        except OSError:
            continue
        os.makedirs(dest_dir, exist_ok=True)
        os.chmod(os.path.join(base, "archive"), 0o700)
        os.chmod(dest_dir, 0o700)
        dest = os.path.join(dest_dir, name)
        n = 1
        while os.path.exists(dest):
            n += 1
            dest = os.path.join(dest_dir, "%s.%d" % (name, n))
        shutil.move(path, dest)
        os.chmod(dest, 0o600)
        moved += 1
    return moved


def main():
    print("archived inbox", split("inbox.jsonl", "received_at"),
          "replied", split("replied.jsonl", "replied_at"),
          "mirror", split("mirror-queue.jsonl", "ts"),
          "mirror-ack", split("mirror-queue-ack.jsonl", "ts"),
          "run-log", split("run-log.jsonl", "ts"),
          "tasks", archive_tasks(),
          "media", archive_media())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
