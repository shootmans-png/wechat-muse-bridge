#!/usr/bin/env python3
"""One-line bridge health status (the operator 2026-12-08). No secrets printed."""
import json, os, time
BASE = os.path.expanduser("~/workspace/wechat-bridge")
def count(name):
    try:
        with open(f"{BASE}/{name}", encoding="utf-8") as f:
            return sum(1 for l in f if l.strip())
    except FileNotFoundError:
        return 0
def pid_alive(path):
    try:
        pid = int(open(path).read().strip()); os.kill(pid, 0); return True
    except Exception:
        return False
def hb_age(path):
    try:
        return int(time.time() - json.load(open(path)).get("ts", 0))
    except Exception:
        return None
listener = pid_alive(f"{BASE}/serve.pid")
inbox = count("inbox.jsonl")
_replied_ids = set()
try:
    for l in open(f"{BASE}/replied.jsonl"):
        if l.strip(): _replied_ids.add(json.loads(l).get("message_id"))
except FileNotFoundError:
    pass
replied = min(len(_replied_ids), inbox)
pending = 0
try:
    pending = sum(1 for l in open(f"{BASE}/state/pending-delegations.jsonl") if l.strip())
except FileNotFoundError:
    pass
acked = set()
try:
    for l in open(f"{BASE}/mirror-queue-ack.jsonl"):
        if l.strip(): acked.add(json.loads(l).get("queue_id"))
except FileNotFoundError:
    pass
unmirrored = 0
try:
    for l in open(f"{BASE}/mirror-queue.jsonl"):
        if l.strip() and json.loads(l).get("queue_id") not in acked:
            unmirrored += 1
except FileNotFoundError:
    pass
sup = hb_age(os.path.expanduser("~/hooks/state/wechat-clawbot-supervisor-heartbeat.json"))
print("连接：%s；消息 %d/%d 已回；待办 %d；待镜像 %d；监督心跳 %s" % (
    "监听运行中" if listener else "监听未运行", replied, inbox,
    pending, unmirrored, ("正常" if sup is not None and sup < 60 else "异常")))
