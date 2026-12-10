#!/usr/bin/env python3
"""Mirror queue: code-generated verbatim mirror pairs (the operator 2026-12-08).

responder_send.py / followup_send.py append one record per sent reply to
mirror-queue.jsonl at send time (original display text + reply text,
copied by code, never hand-typed by the agent). The responder then runs:
  mirror_queue.py next        # prints queue_id + exact pair to post, or NONE
  mirror_queue.py ack <id>    # after posting to the side chat
Acked ids go to mirror-queue-ack.jsonl; each pair is offered once.
"""
import json, os, sys
BASE = os.path.expanduser("~/workspace/wechat-bridge")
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
    elif cmd == "ack" and len(sys.argv) > 2:
        with open(ACK, "a", encoding="utf-8") as f:
            f.write(json.dumps({"queue_id": sys.argv[2]}, ensure_ascii=False) + "\n")
        os.chmod(ACK, 0o600)
        print("ACKED")
    else:
        print("FAIL usage"); sys.exit(1)

if __name__ == "__main__":
    main()
