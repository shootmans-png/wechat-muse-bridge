#!/usr/bin/env python3
"""Audit trail for bridge changes (audit step 10).

Every change to the bridge records one append-only JSONL entry:
who / when / what / why / test result / rollback path, plus the files
touched and whether the operator approved. Written at change time by the
changer (agent or human), not reconstructed from memory later.
File is 0600, appends are flock-ed and fsync-ed; credential-looking
keys are redacted (see run_log.py). Never record tokens or message
text here.

Library:
  from audit_trail import record
  record(who="Luna", what="...", why="...", test="...", rollback="...",
         files=[...], approved_by="the operator")
CLI:
  audit_trail.py add --who Luna --what "..." --why "..." \
      --test "..." --rollback "..." [--files a.py,b.py] [--approved-by the operator]
  audit_trail.py tail [n]
Path override: WECHAT_AUDIT_TRAIL env var (tests / dry runs).
"""
import argparse
import fcntl
import json
import os
import sys
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
DEFAULT_PATH = os.path.join(BASE, "audit-trail.jsonl")
_SENSITIVE = ("token", "secret", "password", "passwd", "api_key", "apikey",
              "authorization", "cookie", "credential", "private_key")


def trail_path():
    return os.environ.get("WECHAT_AUDIT_TRAIL") or DEFAULT_PATH


def _redact(value):
    if isinstance(value, dict):
        return {k: ("<redacted>" if any(s in k.lower() for s in _SENSITIVE)
                    else _redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


def record(who, what, why, test, rollback, files=None, approved_by=None,
           path=None):
    """Append one audit entry. All of who/what/why/test/rollback are
    required -- an entry without a test result or rollback path is not
    an audit entry."""
    for name, val in (("who", who), ("what", what), ("why", why),
                      ("test", test), ("rollback", rollback)):
        if not str(val or "").strip():
            raise ValueError("audit entry missing required field: " + name)
    rec = {"ts": datetime.now(timezone.utc).isoformat(),
           "who": str(who), "what": str(what), "why": str(why),
           "test": str(test), "rollback": str(rollback),
           "files": [str(f) for f in (files or [])],
           "approved_by": approved_by}
    rec = _redact(rec)
    target = path or trail_path()
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return rec


def tail(n=20, path=None):
    target = path or trail_path()
    try:
        with open(target, encoding="utf-8") as f:
            lines = [ln.rstrip("\n") for ln in f if ln.strip()]
    except FileNotFoundError:
        return []
    return lines[-n:]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "tail":
        n = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 20
        for line in tail(n):
            print(line)
        return 0
    if argv and argv[0] == "add":
        p = argparse.ArgumentParser(prog="audit_trail.py add")
        p.add_argument("--who", required=True)
        p.add_argument("--what", required=True)
        p.add_argument("--why", required=True)
        p.add_argument("--test", required=True)
        p.add_argument("--rollback", required=True)
        p.add_argument("--files", default="")
        p.add_argument("--approved-by", default=None)
        a = p.parse_args(argv[1:])
        files = [f.strip() for f in a.files.split(",") if f.strip()]
        rec = record(a.who, a.what, a.why, a.test, a.rollback,
                     files=files, approved_by=a.approved_by)
        print(json.dumps(rec, ensure_ascii=False))
        return 0
    print("FAIL usage: audit_trail.py add --who .. --what .. --why .. "
          "--test .. --rollback .. | tail [n]")
    return 1


if __name__ == "__main__":
    sys.exit(main())
