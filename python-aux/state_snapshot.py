#!/usr/bin/env python3
"""Daily state snapshot + restore drill (cleanup batch D, 2026-12-12).

  state_snapshot.py snapshot [--base DIR]   # copy state/ -> archive/
                                            # state-snapshots/<UTC date>/
                                            # prune snapshots > 14 days
  state_snapshot.py restore <snapshot-dir> <target-dir>
                                            # copy back (drill or real
                                            # recovery; target must be
                                            # empty or --force)
  state_snapshot.py list

Excludes sockets, locks, pid files (regenerable / live-only).
Snapshot dirs 0700, files 0600 -- state carries session material.
Never prints file contents. Restore never overwrites a non-empty
target without --force, and never touches the live state/ unless
the caller explicitly points it there with --force.
"""
import argparse
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
KEEP_DAYS = 14
SKIP_SUFFIXES = (".sock", ".lock", ".pid")


def _snap_root(base):
    return os.path.join(base, "archive", "state-snapshots")


def snapshot(base=None, now=None):
    base = base or BASE
    now = now or datetime.now(timezone.utc)
    src = os.path.join(base, "state")
    dest = os.path.join(_snap_root(base),
                        now.strftime("%Y%m%dT%H%M%SZ"))
    os.makedirs(dest, exist_ok=True)
    os.chmod(os.path.join(base, "archive"), 0o700)
    os.chmod(_snap_root(base), 0o700)
    os.chmod(dest, 0o700)
    copied = []
    try:
        names = os.listdir(src)
    except OSError:
        names = []
    for name in names:
        if name.endswith(SKIP_SUFFIXES):
            continue
        path = os.path.join(src, name)
        if not os.path.isfile(path):
            continue
        shutil.copy2(path, os.path.join(dest, name))
        os.chmod(os.path.join(dest, name), 0o600)
        copied.append(name)
    # Prune snapshots older than KEEP_DAYS (by dir name stamp).
    cutoff = now - timedelta(days=KEEP_DAYS)
    pruned = []
    for name in os.listdir(_snap_root(base)):
        try:
            stamp = datetime.strptime(
                name, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if stamp < cutoff:
            shutil.rmtree(os.path.join(_snap_root(base), name))
            pruned.append(name)
    return {"snapshot": dest, "files": sorted(copied),
            "pruned": pruned}


def restore(snap_dir, target, force=False):
    if os.path.isdir(target) and os.listdir(target) and not force:
        return {"ok": False, "error": "target_not_empty",
                "hint": "pass --force to overwrite"}
    os.makedirs(target, exist_ok=True)
    os.chmod(target, 0o700)
    copied = []
    for name in os.listdir(snap_dir):
        path = os.path.join(snap_dir, name)
        if not os.path.isfile(path):
            continue
        shutil.copy2(path, os.path.join(target, name))
        os.chmod(os.path.join(target, name), 0o600)
        copied.append(name)
    return {"ok": True, "restored_to": target,
            "files": sorted(copied)}


def main(argv=None):
    p = argparse.ArgumentParser(prog="state_snapshot.py")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("snapshot")
    s.add_argument("--base", default=None)
    r = sub.add_parser("restore")
    r.add_argument("snapshot_dir")
    r.add_argument("target")
    r.add_argument("--force", action="store_true")
    sub.add_parser("list").add_argument("--base", default=None)
    a = p.parse_args(argv)
    import json
    if a.cmd == "snapshot":
        print(json.dumps(snapshot(a.base), ensure_ascii=False))
        return 0
    if a.cmd == "restore":
        out = restore(a.snapshot_dir, a.target, a.force)
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out["ok"] else 2
    if a.cmd == "list":
        root = _snap_root(a.base or BASE)
        try:
            print("\n".join(sorted(os.listdir(root))) or "none")
        except OSError:
            print("none")
        return 0
    p.print_usage(sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
