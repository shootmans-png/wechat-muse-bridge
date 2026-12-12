#!/usr/bin/env python3
"""Offline tests for the 2026-12-12 deep optimization (Bruce:
"继续深度优化"). No network, no real WeChat, temp dirs only.

Covers:
- bridge_common.find_record / already_sent: reverse scan +
  substring prefilter stays exact (id inside another message's
  text must not false-match; duplicate detection unchanged).
- responder_heartbeat.watcher_beat: 5 s write throttle, agent
  fields preserved, writes resume after the interval.
- responder_check.py (subprocess, temp base): check-state prunes
  replied_ids/message_status to pending (+processing), idle poll
  does not rewrite the state file, and a shrunk inbox (archive)
  rescans BOTH files so an already-replied message is not
  re-delivered and pending is not duplicated.
Run: python3 ~/workspace/wechat-bridge/tests/test_deep_optimize.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
FAIL = 0


def check(name, cond, extra=""):
    global FAIL
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))
    if not cond:
        FAIL += 1


# --- bridge_common scans -------------------------------------------
TMP = tempfile.mkdtemp(prefix="deep-opt-")
os.makedirs(os.path.join(TMP, "state"))
os.environ["WECHAT_BRIDGE_BASE"] = TMP
import bridge_common  # noqa: E402

def wjsonl(name, rows):
    with open(os.path.join(TMP, name), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

wjsonl("inbox.jsonl", [
    {"message": {"message_id": 111}, "text": "old"},
    # 222 appears inside this text but is not this record's id.
    {"message": {"message_id": 333}, "text": "see 222 please"},
    {"message": {"message_id": 222}, "text": "target"},
])
rec = bridge_common.find_record(222)
check("find_record exact despite id-in-text", rec and rec["text"] == "target")
check("find_record oldest still found",
      bridge_common.find_record(111)["text"] == "old")
check("find_record miss", bridge_common.find_record(999) is None)

wjsonl("replied.jsonl", [
    {"message_id": 111, "reply_text": "hi"},
    {"message_id": 222, "reply_text": "mention 111 in text"},
])
wjsonl("mirror-queue.jsonl", [
    {"message_id": 333, "reply_text": "mirrored"},
])
check("already_sent hit replied", bridge_common.already_sent(111, "hi"))
check("already_sent hit mirror", bridge_common.already_sent(333, "mirrored"))
check("already_sent different text allowed",
      not bridge_common.already_sent(111, "other"))
check("already_sent id-in-text no false hit",
      not bridge_common.already_sent(111, "mention 111 in text"))
check("already_sent miss", not bridge_common.already_sent(999, "hi"))

# Tail-chunk boundary: a line split by the seek must reassemble.
big = os.path.join(TMP, "big.jsonl")
rows = [{"n": i, "pad": "x" * 50} for i in range(200)]
with open(big, "w") as f:
    for r in rows:
        f.write(json.dumps(r) + "\n")
got = [json.loads(ln)["n"]
       for ln in bridge_common._lines_reverse(big, tail_bytes=1000)]
check("lines_reverse reassembles boundary line, exact reverse order",
      got == list(range(199, -1, -1)), got[:5])

# --- watcher_beat throttle -----------------------------------------
import responder_heartbeat as hb  # noqa: E402

HB = os.path.join(TMP, "hb.json")
now = int(time.time())
hb.beat("polling", session_id="s1", now=now, path=HB, renew_lease=False)
mtime1 = os.stat(HB).st_mtime_ns
rec = hb.watcher_beat(now=now + 2, path=HB)
check("watcher_beat throttled within 5s (no rewrite)",
      os.stat(HB).st_mtime_ns == mtime1 and rec["source"] == "agent")
rec = hb.watcher_beat(now=now + 6, path=HB)
check("watcher_beat writes after interval, agent fields kept",
      rec["source"] == "watcher" and rec["agent_ts"] == now
      and rec["session_id"] == "s1" and rec["ts"] == now + 6)

# --- responder_check state pruning / dirty-write / shrink ----------
CB = tempfile.mkdtemp(prefix="deep-opt-check-")
os.makedirs(os.path.join(CB, "state"))
with open(os.path.join(CB, "state", "session.json"), "w") as f:
    json.dump({"ilink_user_id": "bound-user"}, f)
now_iso = datetime.now(timezone.utc).isoformat()

def inbox_row(mid, text):
    return {"message": {"message_id": mid, "from_user_id": "bound-user"},
            "text": text, "item_types": [], "received_at": now_iso}

def run_check():
    env = dict(os.environ, WECHAT_BRIDGE_BASE=CB,
               WECHAT_RESPONDER_HEARTBEAT=os.path.join(CB, "hb.json"),
               WECHAT_RUN_LOG=os.path.join(CB, "run-log.jsonl"))
    env.pop("WECHAT_RESPONDER_TOKEN", None)
    r = subprocess.run([sys.executable,
                        os.path.join(BASE, "responder_check.py")],
                       capture_output=True, text=True, env=env, timeout=30)
    return r.stdout.strip()

with open(os.path.join(CB, "inbox.jsonl"), "w") as f:
    for mid in (1001, 1002, 1003):
        f.write(json.dumps(inbox_row(mid, "m%d" % mid)) + "\n")
with open(os.path.join(CB, "replied.jsonl"), "w") as f:
    for mid in (1001, 1002):
        f.write(json.dumps({"message_id": mid, "reply_text": "r"}) + "\n")
out = json.loads(run_check())
check("check delivers oldest unreplied", out["message_id"] == 1003, out)
st = json.load(open(os.path.join(CB, "state", "check-state.json")))
check("replied_ids pruned to pending", st["replied_ids"] == [], st)
check("message_status pruned to pending",
      set(st["message_status"]) == {"1003"}, st)
check("pending holds only unreplied", len(st["pending_lines"]) == 1)

# Idle poll must not rewrite state (same inode + mtime).
sp = os.path.join(CB, "state", "check-state.json")
before = (os.stat(sp).st_ino, os.stat(sp).st_mtime_ns)
out2 = json.loads(run_check())
after = (os.stat(sp).st_ino, os.stat(sp).st_mtime_ns)
check("idle poll re-delivers pending (unchanged semantics)",
      out2["message_id"] == 1003)
check("state file not rewritten when unchanged", before == after)

# Archive shrink: inbox rewritten smaller (1001 dropped). Both
# offsets must reset so replied 1002 is NOT re-delivered.
with open(os.path.join(CB, "inbox.jsonl"), "w") as f:
    for mid in (1002, 1003):
        f.write(json.dumps(inbox_row(mid, "m%d" % mid)) + "\n")
out3 = json.loads(run_check())
check("after inbox shrink, replied not re-delivered",
      out3["message_id"] == 1003, out3)
st = json.load(open(sp))
check("pending not duplicated after rescan",
      len(st["pending_lines"]) == 1, st["pending_lines"])

print("ALL PASS" if FAIL == 0 else "%d FAILURES" % FAIL)
sys.exit(1 if FAIL else 0)
