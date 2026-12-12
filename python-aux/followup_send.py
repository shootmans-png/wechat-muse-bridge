#!/usr/bin/env python3
"""Send a follow-up reply (long-task result) for a message_id.
Reply text on stdin. Bound-sender gate, context_token via stdin, does
NOT mark replied (responder_send.py already did on the progress reply).
On success appends a code-generated verbatim mirror record to
mirror-queue.jsonl. Prints only SENT, ALREADY-SENT, or FAIL <reason>.
No secrets printed.

Step 6 (audit 2026-12-12) send idempotency: check -> send -> record
runs under bridge_common.send_lock(). An exact duplicate (same
message_id + same reply text already in replied.jsonl /
mirror-queue.jsonl) prints ALREADY-SENT and sends nothing; a
different follow-up text for the same message_id is allowed (that is
the normal progress -> follow-up flow). The mirror append is fsynced
before SENT, and a deterministic --progress-key is passed to Rust so
a retry of a >4000-char follow-up resumes chunking instead of
resending accepted chunks (see bridge_common.run_rust_send for the
pre-rebuild fallback).
"""
import json, os, sys, uuid
from datetime import datetime, timezone
BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
from bridge_common import (already_sent, append_jsonl_fsync,
                           original_display, progress_key, run_rust_send,
                           send_lock)
mid = int(sys.argv[1])
reply = sys.stdin.read().strip()
if not reply:
    print("FAIL empty-reply"); sys.exit(1)
with send_lock():
    try:
        with open(f"{BASE}/state/session.json", encoding="utf-8") as f:
            bound = json.load(f).get("ilink_user_id")
    except Exception:
        bound = None
    if not bound:
        print("FAIL no-bound-sender"); sys.exit(1)
    rec = None
    with open(f"{BASE}/inbox.jsonl", encoding="utf-8") as f:
        for line in f:
            try: r = json.loads(line)
            except Exception: continue
            if (r.get("message") or {}).get("message_id") == mid:
                rec = r; break
    if rec is None:
        print("FAIL not-found"); sys.exit(1)
    msg = rec["message"]; to = msg["from_user_id"]
    if to != bound:
        print("FAIL wrong-sender"); sys.exit(1)
    if already_sent(mid, reply):
        print("ALREADY-SENT"); sys.exit(0)
    res = run_rust_send(to, reply, msg.get("context_token") or "",
                        progress_key(mid, reply, "followup"))
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0 or "sendMessage OK" not in out:
        print("FAIL send rc=%d %s" % (res.returncode, out[:200])); sys.exit(1)
    now = datetime.now(timezone.utc).isoformat()
    append_jsonl_fsync(f"{BASE}/mirror-queue.jsonl",
                       {"queue_id": uuid.uuid4().hex, "message_id": mid,
                        "original": original_display(rec),
                        "reply_text": reply, "ts": now})
    print("SENT")
