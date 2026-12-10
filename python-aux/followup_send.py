#!/usr/bin/env python3
"""Send a follow-up reply (long-task result) for a message_id.
Reply text on stdin. Bound-sender gate, context_token via stdin, does
NOT mark replied (responder_send.py already did on the progress reply).
On success appends a code-generated verbatim mirror record to
mirror-queue.jsonl. Prints only SENT or FAIL <reason>. No secrets printed.
"""
import json, os, subprocess, sys, uuid
from datetime import datetime, timezone
BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
from bridge_common import original_display
mid = int(sys.argv[1])
reply = sys.stdin.read().strip()
if not reply:
    print("FAIL empty-reply"); sys.exit(1)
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
env = dict(os.environ); env["WECHAT_BRIDGE_DIR"] = BASE
res = subprocess.run(
    [os.path.expanduser("~/workspace/wechat-bridge-rs/target/release/wechat-bridge-rs"),
     "send", "--to", to, "--text", reply, "--context-token-stdin"],
    input=msg.get("context_token") or "", capture_output=True, text=True,
    env=env, timeout=120)
out = (res.stdout + res.stderr).strip()
if res.returncode != 0 or "sendMessage OK" not in out:
    print("FAIL send rc=%d %s" % (res.returncode, out[:200])); sys.exit(1)
now = datetime.now(timezone.utc).isoformat()
original = original_display(rec)
with open(f"{BASE}/mirror-queue.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"queue_id": uuid.uuid4().hex, "message_id": mid,
                        "original": original, "reply_text": reply, "ts": now},
                       ensure_ascii=False) + "\n")
os.chmod(f"{BASE}/mirror-queue.jsonl", 0o600)
print("SENT")
