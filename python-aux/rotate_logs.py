#!/usr/bin/env python3
"""Rotate oversized bridge text logs (audit step 9).

Dry-run by default: prints what would rotate and changes nothing.
  rotate_logs.py                 # plan only
  rotate_logs.py --apply         # actually rotate
  rotate_logs.py --max-bytes N   # threshold (default 5 MiB)
  rotate_logs.py --base DIR      # bridge dir (tests)

Only plain text logs rotate (serve.log, supervisor.log;
mirror-direct.log was archived as an orphan 2026-12-12, cleanup batch A). inbox/replied/mirror jsonl are records, not logs:
archive_records.py owns those; this script never touches them, state/,
media/, or tasks/.

Rotation is copytruncate: copy to archive/logs/<name>.<UTC stamp>,
fsync, then truncate the live file in place. The inode (and any open
writer fd, e.g. the listener's shell redirect) is preserved, so
writers keep logging without a restart. Rotated copies are 0600 in a
0700 dir; the live log is tightened to 0600. Rotated logs are kept,
never deleted by this script.
"""
import argparse
import os
import shutil
import sys
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
LOG_NAMES = ("serve.log", "supervisor.log")
DEFAULT_MAX_BYTES = 5 * 1024 * 1024


def plan(base=None, max_bytes=DEFAULT_MAX_BYTES):
    base = base or BASE
    out = []
    for name in LOG_NAMES:
        path = os.path.join(base, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        out.append({"name": name, "path": path, "size": size,
                    "rotate": size > max_bytes})
    return out


def rotate_one(entry, base):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_dir = os.path.join(base, "archive", "logs")
    os.makedirs(dest_dir, exist_ok=True)
    os.chmod(os.path.join(base, "archive"), 0o700)
    os.chmod(dest_dir, 0o700)
    dest = os.path.join(dest_dir, "%s.%s" % (entry["name"], stamp))
    n = 1
    while os.path.exists(dest):
        n += 1
        dest = os.path.join(dest_dir,
                            "%s.%s.%d" % (entry["name"], stamp, n))
    # Copy first, fsync, only then truncate the live file.
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out, open(entry["path"], "rb") as src:
        shutil.copyfileobj(src, out)
        out.flush()
        os.fsync(out.fileno())
    os.chmod(dest, 0o600)
    with open(entry["path"], "r+b") as f:
        f.truncate(0)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(entry["path"], 0o600)
    return dest


def main(argv=None):
    p = argparse.ArgumentParser(prog="rotate_logs.py")
    p.add_argument("--apply", action="store_true",
                   help="actually rotate (default: dry-run plan only)")
    p.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    p.add_argument("--base", default=None)
    a = p.parse_args(argv)
    base = a.base or BASE
    entries = plan(base, a.max_bytes)
    if not entries:
        print("no logs found under %s" % base)
        return 0
    for e in entries:
        if not e["rotate"]:
            print("keep   %s %d bytes (<= %d)" % (e["name"], e["size"],
                                                  a.max_bytes))
        elif a.apply:
            dest = rotate_one(e, base)
            print("rotated %s %d bytes -> %s" % (e["name"], e["size"],
                                                 dest))
        else:
            print("would rotate %s %d bytes (> %d) [dry-run]"
                  % (e["name"], e["size"], a.max_bytes))
    if not a.apply:
        print("dry-run: nothing changed; re-run with --apply to rotate")
    return 0


if __name__ == "__main__":
    sys.exit(main())
