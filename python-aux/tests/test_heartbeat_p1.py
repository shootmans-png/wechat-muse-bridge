#!/usr/bin/env python3
"""Offline tests for heartbeat weakness fix P1 (2026-12-12, Bruce
approved "可以的，做下去"). No network, no real WeChat, temp dirs.

1. Heartbeat carries session_id+stage, updated on handling/dispatch/
   result collection; seq proves progression vs empty spinning.
2. Keepalive cap: stops substituting 600 s after the last agent
   beat, so the alarm can fire.
3. Down judgement = heartbeat age + task registry.
4. Lease renewed only by the responder agent's beat, never by
   watcher/keepalive; expired lease = truly gone.
Run: python3 ~/workspace/wechat-bridge/tests/test_heartbeat_p1.py
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
TMP = tempfile.mkdtemp(prefix="heartbeat-p1-")
os.makedirs(os.path.join(TMP, "tasks"))
os.makedirs(os.path.join(TMP, "state"))
HB = os.path.join(TMP, "state", "heartbeat.json")
os.environ.update({
    "WECHAT_RESPONDER_HEARTBEAT": HB,
    "WECHAT_TASKS_DIR": os.path.join(TMP, "tasks"),
    "WECHAT_STATE_DIR": os.path.join(TMP, "state"),
    "WECHAT_RESPONDER_LEASE": os.path.join(TMP, "state", "lease.json"),
    "WECHAT_RUN_LOG": os.path.join(TMP, "run.jsonl"),
    "WECHAT_DISABLE_TYPING": "1",
})
sys.path.insert(0, BASE)
import responder_heartbeat as hb  # noqa: E402
import responder_lease as lease  # noqa: E402
import task_advance  # noqa: E402
import task_submit  # noqa: E402

PASS = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))
    assert cond, name
    PASS.append(name)


def iso(dt):
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


now = int(time.time())

# --- 4+1: acquire gives session_id; agent beat renews lease ---
rc, a = lease.acquire(owner="responder", now=now - 500)
check("acquire returns session_id", rc == 0 and a["session_id"])
os.environ["WECHAT_RESPONDER_TOKEN"] = a["token"]
os.environ["WECHAT_RESPONDER_SESSION_ID"] = a["session_id"]
out = hb.beat("handling", message_id=42, now=now - 400)
rec = json.load(open(HB))
check("beat carries session+stage+message",
      rec["session_id"] == a["session_id"] and rec["stage"] == "handling"
      and rec["message_id"] == 42 and rec["agent_ts"] == now - 400
      and rec["seq"] == 1 and out["lease"] == "renewed", rec)
check("beat renewed lease", lease.status(now=now)["age_secs"] == 400)

# --- 1: watcher/keepalive preserve agent fields, seq frozen ---
hb.watcher_beat(now=now - 10)
rec = json.load(open(HB))
check("watcher preserves agent signal",
      rec["agent_ts"] == now - 400 and rec["seq"] == 1
      and rec["source"] == "watcher" and rec["ts"] == now - 10, rec)
check("keepalive writes script signal only",
      hb.keepalive_beat(42, until=now + 600, now=now - 5))
rec = json.load(open(HB))
check("keepalive preserves agent signal",
      rec["agent_ts"] == now - 400 and rec["seq"] == 1
      and rec["source"] == "keepalive"
      and rec["keepalive_message_id"] == 42, rec)
check("watcher/keepalive did not renew lease",
      lease.status(now=now)["age_secs"] == 400)

# --- 2: keepalive cap anchored to last agent beat (600 s) ---
check("keepalive refused past cap from agent beat",
      hb.keepalive_beat(42, until=now + 5000, now=now - 400 + 600)
      is False)
check("cap refusal wrote nothing",
      json.load(open(HB))["ts"] == now - 5)
# agent returns -> beat advances seq/stage, keepalive may substitute again
hb.beat("collecting", message_id=42, task_id="wx-1", now=now)
rec = json.load(open(HB))
check("collection beat advances seq+stage",
      rec["seq"] == 2 and rec["stage"] == "collecting"
      and rec["task_id"] == "wx-1", rec)
check("keepalive allowed after agent return",
      hb.keepalive_beat(42, until=now + 600, now=now + 10))
# agent moved to another message -> old keepalive exits
hb.beat("handling", message_id=99, now=now + 20)
check("keepalive exits when agent moved on",
      hb.keepalive_beat(42, until=now + 600, now=now + 30) is False)

# --- 1: dispatch/collection beats via task_advance (responder) ---
r = task_submit.submit("777", "查", executor="subagent", label="hb")
tid = r["task_id"]
seq_before = json.load(open(HB))["seq"]
check("dispatch advance", task_advance.advance(tid, "dispatched")[0] == 0)
rec = json.load(open(HB))
check("dispatch beat stage+task",
      rec["stage"] == "dispatching" and rec["task_id"] == tid
      and rec["seq"] == seq_before + 1, rec)
with open(os.path.join(TMP, "tasks", tid + ".result.json"), "w") as f:
    json.dump({"status": "done", "summary": "ok"}, f)
check("result_ready advance",
      task_advance.advance(tid, "result_ready")[0] == 0)
check("collection beat", json.load(open(HB))["stage"] == "collecting")
# sub-agent actor must not impersonate the responder beat
seq_before = json.load(open(HB))["seq"]
task_advance.advance(tid, "verified", note="checked", actor="subagent")
check("subagent advance does not beat",
      json.load(open(HB))["seq"] == seq_before)

# --- 3: down judgement = agent age + task registry ---
# Agent stale, but ticket dispatched within deadline -> not down.
hb.beat("handling", message_id=777, now=now - 5000)
v = hb.assess(now=now)
check("task progressing = not down",
      v["down"] is False and v["reason"] == "task_progressing", v)
# Close the ticket out -> both stopped -> down (keepalive spinning).
for stage, kw in (("verified", {"note": "ok"}), ("reported", {}),
                  ("typing_off", {}), ("closed", {})):
    task_advance.advance(tid, stage, **kw)
hb.beat("handling", message_id=777, now=now - 5000)
hb.keepalive_beat(777, until=now - 4400, now=now - 4450)  # within cap then
rec = json.load(open(HB))
rec["source"] = "keepalive"
rec["ts"] = now  # keepalive still spinning, ts fresh
json.dump(rec, open(HB, "w"))
v = hb.assess(now=now)
check("keepalive empty-spin = down despite fresh ts",
      v["down"] is True and v["reason"] in (
          "keepalive_empty_spin", "lease_expired_agent_stale_no_task"), v)
# Fresh agent beat -> alive regardless of tasks.
hb.beat("idle", now=now)
v = hb.assess(now=now + 10)
check("agent fresh = alive",
      v["down"] is False and v["reason"] == "agent_fresh", v)
# Result stuck unreported > collecting window -> not progressing.
r2 = task_submit.submit("888", "查2", executor="subagent", label="hb2")
tid2 = r2["task_id"]
task_advance.advance(tid2, "dispatched")
with open(os.path.join(TMP, "tasks", tid2 + ".result.json"), "w") as f:
    json.dump({"status": "done"}, f)
task_advance.advance(tid2, "result_ready")
t = task_submit.load_task(tid2)
old = iso(datetime.now(timezone.utc) - timedelta(minutes=30))
t["stage_at"]["result_ready"] = old
task_submit.save_task(t)
hb.beat("handling", message_id=888, now=now - 5000)
v = hb.assess(now=now)
check("stuck result collection = down",
      v["down"] is True, v)
# Waiting approval (notified) -> progressing, not down.
task_advance.advance(tid2, "waiting_approval",
                     approval_what="git push")
t = task_submit.load_task(tid2)
t["approval_notified_at"] = iso(datetime.now(timezone.utc))
task_submit.save_task(t)
hb.beat("handling", message_id=888, now=now - 5000)
v = hb.assess(now=now)
check("waiting approval notified = not down",
      v["down"] is False and v["task_why"] == "waiting_approval_notified",
      v)

# --- 4: expired lease = truly gone; new acquire fences old ---
rc, b = lease.acquire(owner="responder2", now=now + 2000)
check("expired lease can be acquired (old truly gone)",
      rc == 0 and b["session_id"] != a["session_id"], b)
check("old holder fenced after expiry+acquire",
      lease.check(a["token"])[0] == 3)
check("lease status exposes session+expired",
      lease.status(now=now + 2000)["session_id"] == b["session_id"]
      and lease.status(now=now + 2000 + 10000)["expired"] is True)
del os.environ["WECHAT_RESPONDER_TOKEN"]
del os.environ["WECHAT_RESPONDER_SESSION_ID"]
check("no identity = no impersonating beat",
      hb.beat_if_agent("idle") is None)

# --- 2: keepalive shell cap + lease untouched (offline) ---
ka = os.path.join(BASE, "tools", "responder_heartbeat_keepalive.sh")
hb2 = os.path.join(TMP, "hb2.json")
json.dump({"ts": now - 700, "agent_ts": now - 700,
           "session_id": "resp-x", "stage": "handling",
           "message_id": 555, "seq": 3}, open(hb2, "w"))
replied = os.path.join(TMP, "replied.jsonl")
open(replied, "w").close()
env = dict(os.environ, WECHAT_KEEPALIVE_HEARTBEAT=hb2,
           WECHAT_KEEPALIVE_REPLIED=replied,
           WECHAT_KEEPALIVE_MAX_SECS="30",
           WECHAT_KEEPALIVE_INTERVAL_SECS="1",
           WECHAT_KEEPALIVE_PIDFILE=os.path.join(TMP, "ka.pid"))
t0 = time.time()
r = subprocess.run(["bash", ka, "555"], capture_output=True, text=True,
                   env=env, timeout=15)
check("keepalive shell exits at agent cap, writes nothing",
      r.returncode == 0 and time.time() - t0 < 8
      and json.load(open(hb2))["ts"] == now - 700, r.stderr)
# legacy heartbeat (no agent signal): bounded by its own until
os.remove(hb2)
env["WECHAT_KEEPALIVE_MAX_SECS"] = "2"
r = subprocess.run(["bash", ka, "555"], capture_output=True, text=True,
                   env=env, timeout=15)
rec = json.load(open(hb2))
check("legacy keepalive bounded + fields",
      r.returncode == 0 and rec["message_id"] == 555
      and rec["source"] == "keepalive"
      and os.stat(hb2).st_mode & 0o777 == 0o600, rec)

# --- bounded watcher: heartbeat_check wake (fake HOME, no WeChat) ---
fake_home = tempfile.mkdtemp(prefix="fake-home-hb-")
bridge = os.path.join(fake_home, "workspace", "wechat-bridge")
os.makedirs(os.path.join(bridge, "tasks"))
os.makedirs(os.path.join(bridge, "state"))
with open(os.path.join(bridge, "responder_check.py"), "w") as f:
    f.write('print("NONE")\n')
env = dict(os.environ, HOME=fake_home, WECHAT_WATCHER_MAX_SECS="2",
           WECHAT_PENDING_INTERVAL_SECS="60")
t0 = time.time()
out = subprocess.run(["bash", os.path.join(BASE, "responder_watch.sh")],
                     capture_output=True, text=True, env=env, timeout=15)
check("watcher bounded heartbeat_check wake",
      json.loads(out.stdout.strip()) == {"heartbeat_check": True}
      and time.time() - t0 < 8, out.stdout + out.stderr)

# legacy assess fallback
json.dump({"ts": now}, open(HB, "w"))
check("legacy fresh heartbeat alive",
      hb.assess(now=now + 10)["reason"] == "legacy_fresh")
for _n in os.listdir(os.path.join(TMP, "tasks")):
    os.remove(os.path.join(TMP, "tasks", _n))
json.dump({"ts": now - 1000}, open(HB, "w"))
check("legacy stale + no progressing task = down",
      hb.assess(now=now)["down"] is True)

print("ALL HEARTBEAT P1 TESTS PASSED (%d checks)" % len(PASS))
