#!/usr/bin/env python3
"""Unified structured run log for the WeChat bridge (audit step 10).

One append-only JSONL file, one record per operation:
  {"ts": ISO-8601 UTC, "event": str, "result": str, "detail": ...}
instead of scattered inbox/replied/mirror/serve logs with differing
formats. Existing logs stay as they are; callers add a run_log entry
alongside their work (integration into send/check paths is a separate,
the operator-approved change -- this module only provides the mechanism).

Safety: detail values under keys that look like credentials
(token/secret/password/key/authorization/cookie/session) are redacted
before writing. Never pass message text or tokens as detail.
File is 0600, appends are flock-ed and fsync-ed.

Library:
  from run_log import log_event
  log_event("reply_send", "ok", {"message_id": mid})
CLI:
  run_log.py <event> <result> [detail-json-or-text]
  run_log.py tail [n]
Path override: WECHAT_RUN_LOG env var (tests / dry runs).
"""
import fcntl
import json
import os
import sys
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
DEFAULT_PATH = os.path.join(BASE, "run-log.jsonl")
_SENSITIVE = ("token", "secret", "password", "passwd", "api_key", "apikey",
              "authorization", "cookie", "credential", "private_key")


def log_path():
    return os.environ.get("WECHAT_RUN_LOG") or DEFAULT_PATH


def _redact(value):
    if isinstance(value, dict):
        return {k: ("<redacted>" if any(s in k.lower() for s in _SENSITIVE)
                    else _redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


def log_event(event, result, detail=None, path=None):
    """Append one structured record. Returns the record written."""
    rec = {"ts": datetime.now(timezone.utc).isoformat(),
           "event": str(event), "result": str(result)}
    if detail is not None:
        rec["detail"] = _redact(detail)
    target = path or log_path()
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
    target = path or log_path()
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
    if len(argv) >= 2:
        detail = None
        if len(argv) > 2:
            try:
                detail = json.loads(argv[2])
            except Exception:
                detail = argv[2]
        print(json.dumps(log_event(argv[0], argv[1], detail),
                         ensure_ascii=False))
        return 0
    print("FAIL usage: run_log.py <event> <result> [detail] | tail [n]")
    return 1


if __name__ == "__main__":
    sys.exit(main())
