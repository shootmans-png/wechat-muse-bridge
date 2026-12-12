#!/usr/bin/env python3
"""Send a follow-up reply (long-task result) for a message_id.
Reply text on stdin. Bound-sender gate, context_token via stdin, does
marks replied with reply_kind=followup (cleanup batch C ledger split:
first_replied from responder_send.py vs followup here; first-reply
latency still keys on the first record per message_id).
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
import json, os, sys, time as _time, uuid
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
    _log("followup_send", "fail", {"stage": "send", "actor": "responder",
         "reason": "lease_lost"})
    print("FAIL lease-lost"); sys.exit(1)
mid = int(sys.argv[1])
reply = sys.stdin.read().strip()
if not reply:
    _log("followup_send", "fail", {"message_id": mid, "stage": "send",
         "actor": "responder", "reason": "empty_reply"})
    print("FAIL empty-reply"); sys.exit(1)
with send_lock():
    try:
        with open(f"{BASE}/state/session.json", encoding="utf-8") as f:
            bound = json.load(f).get("ilink_user_id")
    except Exception:
        bound = None
    if not bound:
        _log("followup_send", "fail", {"message_id": mid,
             "stage": "send", "actor": "responder", "reason": "no_bound_sender"})
        print("FAIL no-bound-sender"); sys.exit(1)
    rec = None
    with open(f"{BASE}/inbox.jsonl", encoding="utf-8") as f:
        for line in f:
            try: r = json.loads(line)
            except Exception: continue
            if (r.get("message") or {}).get("message_id") == mid:
                rec = r; break
    if rec is None:
        _log("followup_send", "fail", {"message_id": mid,
             "stage": "send", "actor": "responder", "reason": "not_found"})
        print("FAIL not-found"); sys.exit(1)
    msg = rec["message"]; to = msg["from_user_id"]
    if to != bound:
        _log("followup_send", "fail", {"message_id": mid,
             "stage": "send", "actor": "responder", "reason": "wrong_sender"})
        print("FAIL wrong-sender"); sys.exit(1)
    if already_sent(mid, reply):
        _log("followup_send", "duplicate", {"message_id": mid, "stage": "send",
             "actor": "responder"})
        print("ALREADY-SENT"); sys.exit(0)
    res = run_rust_send(to, reply, msg.get("context_token") or "",
                        progress_key(mid, reply, "followup"))
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0 or "sendMessage OK" not in out:
        _log("followup_send", "fail", {"message_id": mid, "stage": "send",
             "actor": "responder", "reason": "send_failed",
             "transport": getattr(res, "transport", None),
             "duration_ms": int((_time.time() - _T0) * 1000)})
        print("FAIL send rc=%d %s" % (res.returncode, out[:200])); sys.exit(1)
    now = datetime.now(timezone.utc).isoformat()
    append_jsonl_fsync(f"{BASE}/replied.jsonl",
                       {"message_id": mid, "replied_at": now,
                        "reply_text": reply,
                        "reply_kind": "followup"})
    append_jsonl_fsync(f"{BASE}/mirror-queue.jsonl",
                       {"queue_id": uuid.uuid4().hex, "message_id": mid,
                        "original": original_display(rec),
                        "reply_text": reply, "ts": now})
    _log("followup_send", "ok", {"message_id": mid, "stage": "sent",
         "actor": "responder",
         "transport": getattr(res, "transport", None),
         "duration_ms": int((_time.time() - _T0) * 1000)})
    try:
        import responder_heartbeat as _hb
        _hb.beat_if_agent("reporting", message_id=mid)
    except Exception:
        pass
    print("SENT")
