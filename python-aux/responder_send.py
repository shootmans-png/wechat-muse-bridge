#!/usr/bin/env python3
"""Send one reply for a message_id. Reply text comes from stdin.
Looks up from_user_id + context_token in inbox.jsonl, sends via the Rust
binary, and only on sendMessage OK appends to replied.jsonl.
Usage: responder_send.py <message_id>  (reply text on stdin)
Prints only SENT or FAIL <short reason>. Never prints any token.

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
"""
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
from bridge_common import original_display

mid = int(sys.argv[1])
reply = sys.stdin.read().strip()
if not reply:
    print("FAIL empty-reply")
    sys.exit(1)

# Bound sender id (never printed or logged). Refuse if it cannot be read.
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
token = msg.get("context_token", "")
env = dict(os.environ)
env["WECHAT_BRIDGE_DIR"] = BASE
# M1: token via stdin (--context-token-stdin), never on argv.
res = subprocess.run(
    [os.path.expanduser("~/workspace/wechat-bridge-rs/target/release/wechat-bridge-rs"),
     "send", "--to", to, "--text", reply, "--context-token-stdin"],
    input=token, capture_output=True, text=True, env=env, timeout=120)
out = (res.stdout + res.stderr).strip()
if res.returncode != 0 or "sendMessage OK" not in out:
    print("FAIL send rc=%d %s" % (res.returncode, out[:200]))
    sys.exit(1)

now = datetime.now(timezone.utc).isoformat()
# L11: "direct post in flight" marker, written before the responder agent
# does its direct post to the side chat.
with open(f"{BASE}/mirror-direct.log", "a", encoding="utf-8") as f:
    f.write(json.dumps(
        {"message_id": mid, "direct_post": "posting", "ts": now},
        ensure_ascii=False) + "\n")
with open(f"{BASE}/replied.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps(
        {"message_id": mid, "replied_at": now, "reply_text": reply},
        ensure_ascii=False) + "\n")
# Mirror record, written by code the moment the reply goes out:
# the hook reads this one file instead of joining inbox + replied.
with open(f"{BASE}/mirror-direct.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps(
        {"message_id": mid, "text": rec.get("text", ""),
         "reply_text": reply, "replied_at": now},
        ensure_ascii=False) + "\n")
# Mirror queue (the operator 2026-12-08): code-generated verbatim pair, so the
# agent forwards instead of hand-copying. See mirror_queue.py.
_original = original_display(rec)
with open(f"{BASE}/mirror-queue.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps(
        {"queue_id": uuid.uuid4().hex, "message_id": mid,
         "original": _original, "reply_text": reply, "ts": now},
        ensure_ascii=False) + "\n")
# M4: keep these files 0600 even if they are ever recreated.
for p in (f"{BASE}/mirror-direct.log", f"{BASE}/replied.jsonl",
          f"{BASE}/mirror-direct.jsonl", f"{BASE}/mirror-queue.jsonl"):
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
print("SENT")
