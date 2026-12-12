#!/usr/bin/env python3
"""Unified structured run log for the WeChat bridge.

Audit step 10 mechanism; wired into hot paths 2026-12-12 (framework
tuning P0-3, Bruce confirmed): message arrival/read (responder_check),
reply/follow-up send ok/fail/duplicate, typing on/off, task stage
check-ins (task_advance), approval expect/detected/done
(approval_notify), responder lease acquire/renew-reject/release and
respawn escalation claim/cap/reset (self_heal).

One append-only JSONL file, one record per operation:
  {"ts": ISO-8601 UTC, "event": str, "result": str,
   "message_id": ..., "task_id": ..., "stage": ..., "actor": ...,
   "duration_ms": ..., "attempt": ..., "detail": {...}}
Correlation fields are promoted to top level when present in detail,
so weekly metrics can answer "which stage, how long" without digging.
Detail must carry IDs/stages only -- never message text (text-like
keys are redacted) and never tokens.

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
              "authorization", "cookie", "credential", "private_key",
              "session")
_TEXT_KEYS = ("text", "original_text", "reply_text", "summary", "what")
_CORRELATION = ("message_id", "task_id", "stage", "actor",
                "duration_ms", "attempt")


def log_path():
    return os.environ.get("WECHAT_RUN_LOG") or DEFAULT_PATH


def _redact(value):
    if isinstance(value, dict):
        return {k: ("<redacted>" if (any(s in k.lower() for s in _SENSITIVE)
                                     or k.lower() in _TEXT_KEYS)
                    else _redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


def log_event(event, result, detail=None, path=None):
    """Append one structured record. Returns the record written."""
    rec = {"ts": datetime.now(timezone.utc).isoformat(),
           "event": str(event), "result": str(result)}
    if isinstance(detail, dict):
        for key in _CORRELATION:
            if detail.get(key) is not None:
                rec[key] = detail[key]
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


def log_event_safe(event, result, detail=None, path=None):
    """log_event that never raises: hot paths must not fail (or worse,
    report failure after a successful send) because logging failed."""
    try:
        return log_event(event, result, detail, path=path)
    except Exception:
        return None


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
