#!/usr/bin/env python3
"""One-line bridge health status (Bruce 2026-12-08). No secrets printed.

待办 counts unfinished tasks/ tickets (queued/running/waiting_approval),
not the archived legacy state/pending-delegations.jsonl (audit step 3).
Stale tickets (deadline passed by >3600 s, or created >86400 s ago) and
corrupt ticket files are shown explicitly; tickets are never deleted here.
Supervisor heartbeat stale threshold is the unified 90 s;
responder health is responder_heartbeat.assess() (agent beat +
task registry, heartbeat P1; SESSION-RESPAWN.md section 2)."""
import json, os, time
from datetime import datetime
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
def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).timestamp()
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
pending = stale = corrupt = 0
_now = time.time()
try:
    _names = os.listdir(f"{BASE}/tasks")
except OSError:
    _names = []
for _name in _names:
    if not _name.endswith(".json") or _name.endswith(".result.json"):
        continue
    try:
        with open(f"{BASE}/tasks/{_name}", encoding="utf-8") as f:
            _task = json.load(f)
    except Exception:
        corrupt += 1
        continue
    if _task.get("status") not in ("queued", "running", "waiting_approval"):
        continue
    pending += 1
    _deadline = parse_iso(_task.get("deadline_at"))
    _created = parse_iso(_task.get("created_at"))
    if ((_deadline is not None and _now > _deadline + 3600)
            or (_created is not None and _now - _created > 86400)):
        stale += 1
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
_pending_text = "%d" % pending
if stale:
    _pending_text += "（过期 %d）" % stale
if corrupt:
    _pending_text += "（损坏票据 %d）" % corrupt
try:
    import sys as _sys
    _sys.path.insert(0, BASE)
    import responder_heartbeat as _hb
    _v = _hb.assess()
    _resp = ("异常(" + _v["reason"] + ")" if _v["down"] else
             "正常(" + str(_v.get("stage") or _v["reason"]) + ")")
except Exception:
    _resp = "未知"
print("连接：%s；消息 %d/%d 已回；待办 %s；待镜像 %d；监督心跳 %s；回复心跳 %s" % (
    "监听运行中" if listener else "监听未运行", replied, inbox,
    _pending_text, unmirrored,
    ("正常" if sup is not None and sup < 90 else "异常"), _resp))
