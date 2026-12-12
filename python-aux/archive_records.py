#!/usr/bin/env python3
"""Archive inbox/replied records older than 30 days into archive/.
Keeps live files small; archived records retained, never deleted.
Run manually or monthly. Prints counts only.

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
                ts = r.get(ts_key) or r.get("received_at") or ""
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                (old if dt < cutoff else keep).append(
                    line if line.endswith("\n") else line + "\n")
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


def main():
    print("archived inbox", split("inbox.jsonl", "received_at"),
          "replied", split("replied.jsonl", "replied_at"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
