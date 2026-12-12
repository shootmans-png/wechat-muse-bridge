#!/usr/bin/env python3
"""Mirror queue: code-generated verbatim mirror pairs (Bruce 2026-12-08).

responder_send.py / followup_send.py append one record per sent reply to
mirror-queue.jsonl at send time (original display text + reply text,
copied by code, never hand-typed by the agent). The responder then runs:
  mirror_queue.py next        # prints queue_id + exact pair to post, or NONE
  mirror_queue.py ack <id>    # after posting to the side chat
Acked ids go to mirror-queue-ack.jsonl; each pair is offered once.

Batch/async (cleanup batch E, 2026-12-12): mirroring is OFF the
responder's serial reply path. The watcher wakes the responder
with {"mirror_check": true} when unacked pairs are waiting and no
new message is pending; the responder then drains in ONE batch:
  mirror_queue.py next-batch [n]   # all unacked pairs (default 20)
  mirror_queue.py ack-batch <id> [<id>...]
next/ack remain for compatibility. Baseline before: serial
next+ack per pair (10 subprocess spawns per 5 pairs, 0.51 s local
sim) plus one side-chat post per pair on the reply path.
"""
import json, os, sys
from datetime import datetime, timezone
BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
from bridge_common import append_jsonl_fsync
QUEUE = f"{BASE}/mirror-queue.jsonl"
ACK = f"{BASE}/mirror-queue-ack.jsonl"

def load(path):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try: out.append(json.loads(line))
                    except Exception: pass
    except FileNotFoundError:
        pass
    return out

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "next":
        acked = {r.get("queue_id") for r in load(ACK)}
        for r in load(QUEUE):
            if r.get("queue_id") not in acked:
                print(json.dumps(r, ensure_ascii=False))
                print("微信新消息：" + r.get("original", ""))
                print("已回：" + r.get("reply_text", ""))
                return
        print("NONE")
    elif cmd == "next-batch":
        limit = int(sys.argv[2]) if len(sys.argv) > 2 else 20
        acked = {r.get("queue_id") for r in load(ACK)}
        shown = 0
        for r in load(QUEUE):
            if r.get("queue_id") in acked:
                continue
            print(json.dumps(r, ensure_ascii=False))
            print("微信新消息：" + r.get("original", ""))
            print("已回：" + r.get("reply_text", ""))
            shown += 1
            if shown >= limit:
                break
        if not shown:
            print("NONE")
    elif cmd == "ack-batch" and len(sys.argv) > 2:
        ts = datetime.now(timezone.utc).isoformat()
        for qid in sys.argv[2:]:
            append_jsonl_fsync(ACK, {"queue_id": qid, "ts": ts})
        print("ACKED %d" % (len(sys.argv) - 2))
    elif cmd == "pending":
        acked = {r.get("queue_id") for r in load(ACK)}
        pend = [r for r in load(QUEUE)
                if r.get("queue_id") not in acked]
        oldest = min((r.get("ts") or "" for r in pend), default=None)
        print(json.dumps({"unacked": len(pend),
                          "oldest_ts": oldest}))
    elif cmd == "ack" and len(sys.argv) > 2:
        # Step 6: fsynced append, so a crash cannot lose the ack and
        # re-offer an already-mirrored pair.
        append_jsonl_fsync(ACK, {"queue_id": sys.argv[2],
            "ts": datetime.now(timezone.utc).isoformat()})
        print("ACKED")
    else:
        print("FAIL usage"); sys.exit(1)

if __name__ == "__main__":
    main()
