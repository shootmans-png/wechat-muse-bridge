#!/usr/bin/env python3
"""Send one reply for a message_id. Reply text comes from stdin.
Looks up from_user_id + context_token in inbox.jsonl, sends via the Rust
binary, and only on sendMessage OK appends to replied.jsonl.
Usage: responder_send.py <message_id>  (reply text on stdin)
Prints only SENT, ALREADY-SENT, or FAIL <short reason>. Never prints
any token.

Bound-sender gate (H1): the sender must be the bound user id from
state/session.json (ilink_user_id). On mismatch, refuse without sending
and without writing replied.jsonl.

M1: the context token is passed to the Rust `send` command via stdin
(`--context-token-stdin`), never on argv, so it is not visible in `ps`.
(Rust added stdin support in the 2026-12-08 audit fixes; the old
--context-token argv flag still exists for compatibility but is not used.)

Mirror is the mirror-queue.jsonl pair only (2026-12-12 cleanup: the
old mirror-direct.log/.jsonl bookkeeping appends had no consumer
left -- hook is health-only, mirror is queue-only -- and cost two
fsynced appends per reply; removed).

Step 6 (audit 2026-12-12) send idempotency: the whole
check -> send -> record sequence runs under bridge_common.send_lock().
An exact duplicate (same message_id + same reply text already in
replied.jsonl / mirror-queue.jsonl) prints ALREADY-SENT and sends
nothing; a different text for the same message_id (progress reply,
then follow-up, or a correction) is still allowed. All appends are
fsynced before SENT is printed. A deterministic --progress-key is
passed to Rust so a retry of a >4000-char reply resumes chunking
instead of resending accepted chunks (chunk-resume activates once
the Rust binary is rebuilt; against an old binary without the flag,
run_rust_send retries once without it — argument-parse failure means
nothing was sent, so this cannot double-send).
"""
import json
import os
import sys
import time as _time
import uuid
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
from bridge_common import (already_sent, append_jsonl_fsync,
                           check_lease_fence,
                           original_display, progress_key, run_rust_send,
                           send_lock)
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None
_T0 = _time.time()

if not check_lease_fence():
    _log("reply_send", "fail", {"stage": "send", "actor": "responder",
         "reason": "lease_lost"})
    print("FAIL lease-lost")
    sys.exit(1)
mid = int(sys.argv[1])
reply = sys.stdin.read().strip()
if not reply:
    _log("reply_send", "fail", {"message_id": mid, "stage": "send",
         "actor": "responder", "reason": "empty_reply"})
    print("FAIL empty-reply")
    sys.exit(1)

# Step 6: serialise duplicate-check + send + record across processes.
with send_lock():
    # Bound sender id (never printed or logged). Refuse if unreadable.
    bound = None
    try:
        with open(f"{BASE}/state/session.json", encoding="utf-8") as f:
            bound = json.load(f).get("ilink_user_id")
    except Exception:
        bound = None
    if not bound:
        _log("reply_send", "fail", {"message_id": mid, "stage": "send",
             "actor": "responder", "reason": "no_bound_sender"})
        print("FAIL no-bound-sender")
        sys.exit(1)

    rec = None
    with open(f"{BASE}/inbox.jsonl", encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if (r.get("message") or {}).get("message_id") == mid:
                rec = r
                break
    if rec is None:
        _log("reply_send", "fail", {"message_id": mid, "stage": "send",
             "actor": "responder", "reason": "not_found"})
        print("FAIL not-found")
        sys.exit(1)

    msg = rec["message"]
    to = msg["from_user_id"]
    if to != bound:
        _log("reply_send", "fail", {"message_id": mid, "stage": "send",
             "actor": "responder", "reason": "wrong_sender"})
        print("FAIL wrong-sender")
        sys.exit(1)

    # Step 6: exact-duplicate block (different text still allowed).
    if already_sent(mid, reply):
        _log("reply_send", "duplicate", {"message_id": mid, "stage": "send",
             "actor": "responder"})
        print("ALREADY-SENT")
        sys.exit(0)

    token = msg.get("context_token", "")
    # M1: token via stdin, never on argv. Step 6: --progress-key makes
    # chunked-send retries resume (run_rust_send falls back safely if
    # the live Rust binary predates the flag).
    res = run_rust_send(to, reply, token, progress_key(mid, reply, "reply"))
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0 or "sendMessage OK" not in out:
        _log("reply_send", "fail", {"message_id": mid, "stage": "send",
             "actor": "responder", "reason": "send_failed",
             "transport": getattr(res, "transport", None),
             "duration_ms": int((_time.time() - _T0) * 1000)})
        print("FAIL send rc=%d %s" % (res.returncode, out[:200]))
        sys.exit(1)

    now = datetime.now(timezone.utc).isoformat()
    append_jsonl_fsync(f"{BASE}/replied.jsonl",
                       {"message_id": mid, "replied_at": now,
                        "reply_text": reply,
                        "reply_kind": "first_replied"})
    # Mirror queue (Bruce 2026-12-08): code-generated verbatim pair, so
    # the agent forwards instead of hand-copying. See mirror_queue.py.
    append_jsonl_fsync(f"{BASE}/mirror-queue.jsonl",
                       {"queue_id": uuid.uuid4().hex, "message_id": mid,
                        "original": original_display(rec),
                        "reply_text": reply, "ts": now})
    _log("reply_send", "ok", {"message_id": mid, "stage": "sent",
         "actor": "responder",
         "transport": getattr(res, "transport", None),
         "duration_ms": int((_time.time() - _T0) * 1000)})
    try:
        import responder_heartbeat as _hb
        _hb.beat_if_agent("reporting", message_id=mid)
    except Exception:
        pass
    print("SENT")
