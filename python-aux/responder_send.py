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

L11: right after a successful send, a {"direct_post": "posting"} line is
appended to mirror-direct.log, marking the direct post as in flight
before the responder agent does its direct post to the side chat (the
agent still writes the final "ok"/"fail" line afterwards; last line per
message_id wins). The hook treats "posting" as in-flight for up to 60s.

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
import uuid
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
from bridge_common import (already_sent, append_jsonl_fsync,
                           original_display, progress_key, run_rust_send,
                           send_lock)

mid = int(sys.argv[1])
reply = sys.stdin.read().strip()
if not reply:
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
        print("FAIL not-found")
        sys.exit(1)

    msg = rec["message"]
    to = msg["from_user_id"]
    if to != bound:
        print("FAIL wrong-sender")
        sys.exit(1)

    # Step 6: exact-duplicate block (different text still allowed).
    if already_sent(mid, reply):
        print("ALREADY-SENT")
        sys.exit(0)

    token = msg.get("context_token", "")
    # M1: token via stdin, never on argv. Step 6: --progress-key makes
    # chunked-send retries resume (run_rust_send falls back safely if
    # the live Rust binary predates the flag).
    res = run_rust_send(to, reply, token, progress_key(mid, reply, "reply"))
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0 or "sendMessage OK" not in out:
        print("FAIL send rc=%d %s" % (res.returncode, out[:200]))
        sys.exit(1)

    now = datetime.now(timezone.utc).isoformat()
    # L11: "direct post in flight" marker, written before the responder
    # agent does its direct post to the side chat. Step 6: fsynced.
    append_jsonl_fsync(f"{BASE}/mirror-direct.log",
                       {"message_id": mid, "direct_post": "posting",
                        "ts": now})
    append_jsonl_fsync(f"{BASE}/replied.jsonl",
                       {"message_id": mid, "replied_at": now,
                        "reply_text": reply})
    # Mirror record, written by code the moment the reply goes out:
    # the hook reads this one file instead of joining inbox + replied.
    append_jsonl_fsync(f"{BASE}/mirror-direct.jsonl",
                       {"message_id": mid, "text": rec.get("text", ""),
                        "reply_text": reply, "replied_at": now})
    # Mirror queue (the operator 2026-12-08): code-generated verbatim pair, so
    # the agent forwards instead of hand-copying. See mirror_queue.py.
    append_jsonl_fsync(f"{BASE}/mirror-queue.jsonl",
                       {"queue_id": uuid.uuid4().hex, "message_id": mid,
                        "original": original_display(rec),
                        "reply_text": reply, "ts": now})
    print("SENT")
