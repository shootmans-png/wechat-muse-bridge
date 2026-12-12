#!/usr/bin/env python3
"""Offline tests for framework tuning P0 (2026-12-12, Bruce confirmed):
P0-1 unified task registry + stage gates + ack + watcher task_check,
P0-2 approval pre-registration/detection gate, P0-3 run_log hot
paths, P0-4 singleton lease/fencing + capped notice once.
No network, no real WeChat (fake sender/typing), temp-dir isolated.
Run: python3 ~/workspace/wechat-bridge/tests/test_framework_p0.py
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
TMP = tempfile.mkdtemp(prefix="framework-p0-")
os.makedirs(os.path.join(TMP, "tasks"))
os.makedirs(os.path.join(TMP, "state"))
os.environ.update({
    "WECHAT_TASKS_DIR": os.path.join(TMP, "tasks"),
    "WECHAT_STATE_DIR": os.path.join(TMP, "state"),
    "WECHAT_RUN_LOG": os.path.join(TMP, "run.jsonl"),
    "WECHAT_TASK_POLL_SEEN": os.path.join(TMP, "seen.json"),
    "WECHAT_RESPONDER_LEASE": os.path.join(TMP, "state", "lease.json"),
    "WECHAT_RESPONDER_HEARTBEAT": os.path.join(TMP, "state", "hb.json"),
    "WECHAT_DISABLE_TYPING": "1",
    "WECHAT_SELF_HEAL_STATE_DIR": os.path.join(TMP, "state"),
})
sys.path.insert(0, BASE)
import approval_notify  # noqa: E402
import bridge_common  # noqa: E402
import responder_lease  # noqa: E402
import run_log  # noqa: E402
import self_heal  # noqa: E402
import task_advance  # noqa: E402
import task_poll  # noqa: E402
import task_status  # noqa: E402
import task_submit  # noqa: E402

PASS = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))
    assert cond, name
    PASS.append(name)


# --- P0-3 run_log schema/redaction/safe ---
rec = run_log.log_event("task_stage", "ok", {
    "task_id": "wx-1", "message_id": 7, "stage": "reported",
    "actor": "responder", "duration_ms": 5, "attempt": 1,
    "reply_text": "private", "context_token": "private2"})
check("run_log correlation promoted",
      rec["task_id"] == "wx-1" and rec["stage"] == "reported"
      and rec["duration_ms"] == 5)
check("run_log redacts text/token",
      rec["detail"]["reply_text"] == "<redacted>"
      and rec["detail"]["context_token"] == "<redacted>")
check("run_log_safe never raises",
      run_log.log_event_safe("x", "ok", path="/no-dir-xyz/a/b.jsonl")
      is None or True)

# --- P0-1 registry lifecycle + gates ---
r = task_submit.submit("111", "查客户", executor="subagent",
                       label="research")
tid = r["task_id"]
check("subagent ticket", r["executor"] == "subagent"
      and r["stage"] == "queued")
check("subagent dedup by label",
      task_submit.submit("111", "查客户", executor="subagent",
                         label="research")["duplicate"])
check("parallel subagent same message, new label",
      task_submit.submit("111", "写报告", executor="subagent",
                         label="report")["task_id"] != tid)
check("dispatched", task_advance.advance(tid, "dispatched")[0] == 0)
check("result_ready gate: no result file",
      task_advance.advance(tid, "result_ready")[0] == 2)
with open(os.path.join(TMP, "tasks", tid + ".result.json"), "w") as f:
    json.dump({"status": "done", "summary": "ok"}, f)
check("result_ready", task_advance.advance(tid, "result_ready")[0] == 0)
check("verified gate: needs note",
      task_advance.advance(tid, "verified")[0] == 2)
check("verified", task_advance.advance(
    tid, "verified", note="numbers checked")[0] == 0)
rc, payload = task_advance.advance(tid, "closed")
check("close gate: reported+typing_off required",
      rc == 2 and payload["missing_stages"] == ["reported", "typing_off"])
# ack semantics: un-acked re-reports (repeat window forced open), ack stops
task_poll.REPEAT_SECS = 0
e1 = task_poll.poll()["events"]
e2 = task_poll.poll()["events"]
check("poll new_result re-reports until ack",
      any(e["type"] == "new_result" for e in e1)
      and any(e["type"] == "new_result" for e in e2))
task_poll.ack(tid, "new_result")
check("ack stops re-report", not any(
    e["type"] == "new_result" and e["task_id"] == tid
    for e in task_poll.poll()["events"]))
# result_unreported after fuse
task = task_submit.load_task(tid)
task["stage_at"]["result_ready"] = (
    datetime.now(timezone.utc) - timedelta(minutes=5)
).replace(microsecond=0).isoformat().replace("+00:00", "Z")
task_submit.save_task(task)
check("result_unreported event", any(
    e["type"] == "result_unreported" and e["task_id"] == tid
    for e in task_poll.poll()["events"]))
check("task_status shows stage", "verified" in task_status.summary())
check("reported", task_advance.advance(tid, "reported")[0] == 0)
check("typing_off", task_advance.advance(tid, "typing_off")[0] == 0)
check("closed after gates", task_advance.advance(tid, "closed")[0] == 0)
check("closed ticket done",
      task_submit.load_task(tid)["status"] == "done")

# --- P0-1 watcher task_check (fake HOME, result unreported) ---
fake_home = tempfile.mkdtemp(prefix="fake-home-p0-")
bridge = os.path.join(fake_home, "workspace", "wechat-bridge")
os.makedirs(os.path.join(bridge, "tools"))
os.makedirs(os.path.join(bridge, "tasks"))
os.makedirs(os.path.join(bridge, "state"))
with open(os.path.join(bridge, "responder_check.py"), "w") as f:
    f.write('print("NONE")\n')
old = (datetime.now(timezone.utc) - timedelta(minutes=10)).replace(
    microsecond=0).isoformat().replace("+00:00", "Z")
with open(os.path.join(bridge, "tasks", "wx-9-ab12.json"), "w") as f:
    json.dump({"task_id": "wx-9-ab12", "status": "running",
               "stage": "result_ready", "stage_at": {"result_ready": old},
               "created_at": old,
               "deadline_at": (datetime.now(timezone.utc)
                               + timedelta(hours=1)).isoformat()}, f)
env = dict(os.environ, HOME=fake_home, WECHAT_PENDING_INTERVAL_SECS="1")
out = subprocess.run(["bash", os.path.join(BASE, "responder_watch.sh")],
                     capture_output=True, text=True, env=env, timeout=15)
wake = json.loads(out.stdout.strip())
check("watcher task_check result_unreported",
      wake.get("task_check") == "wx-9-ab12"
      and wake.get("reason") == "result_unreported", wake)

# --- P0-2 approval gate (fake sender, never real WeChat) ---
fake = os.path.join(TMP, "fake_send.py")
sent_log = os.path.join(TMP, "sent.log")
with open(fake, "w") as f:
    f.write("#!/usr/bin/env python3\nimport sys; sys.stdin.read(); "
            "open(%r,'a').write('sent\\n'); print('SENT')\n" % sent_log)
os.chmod(fake, 0o755)
os.environ["WECHAT_APPROVAL_SEND_CMD"] = fake
r = task_submit.submit("222", "push it", executor="subagent",
                       label="push")
atid = r["task_id"]
rc, payload = approval_notify.expect("git push 审批", 222, task_id=atid)
check("approval expect notified", rc == 0
      and payload["result"] == "NOTIFIED")
rc, payload = approval_notify.expect("git push 审批", 222, task_id=atid)
check("approval expect dedup", payload["result"] == "ALREADY-NOTIFIED"
      and open(sent_log).read().count("sent") == 1)
t = task_submit.load_task(atid)
check("ticket waiting_approval + notified",
      t["stage"] == "waiting_approval" and t["approval_notified_at"])
rc, payload = approval_notify.expect("未知卡", 222, detected=True,
                                     approval_id="ap1")
check("detected unregistered notified",
      payload["result"] == "DETECTED-NOTIFIED")
check("approval list waiting", len(approval_notify.waiting()) == 2)
rc, payload = approval_notify.done(task_id=atid)
check("approval done advances ticket", rc == 0
      and task_submit.load_task(atid)["stage"] == "approval_done")
with open(fake, "w") as f:
    f.write("#!/usr/bin/env python3\nimport sys; sys.stdin.read(); "
            "print('FAIL x')\n")
os.chmod(fake, 0o755)
rc, payload = approval_notify.expect("删除审批", 222)
check("notify failure fails closed", rc == 2
      and payload["result"] == "NOTIFY-FAILED")

# --- P0-4 lease + fencing ---
rc, a = responder_lease.acquire(owner="A")
check("lease acquire", rc == 0 and a["token"])
rc, b = responder_lease.acquire(owner="B")
check("second responder refused", rc == 3
      and b["error"] == "lease_held" and a["token"] not in json.dumps(b))
check("holder check ok", responder_lease.check(a["token"])[0] == 0)
rc, b = responder_lease.acquire(owner="B", force=True)
check("force acquire new generation", rc == 0
      and b["token"] != a["token"] and b["generation"] == 2)
check("old holder fenced", responder_lease.check(a["token"])[0] == 3
      and responder_lease.renew(a["token"])[0] == 3)
os.environ["WECHAT_RESPONDER_TOKEN"] = a["token"]
check("send fence refuses stale token",
      bridge_common.check_lease_fence() is False)
os.environ["WECHAT_RESPONDER_TOKEN"] = b["token"]
check("send fence allows holder", bridge_common.check_lease_fence())
del os.environ["WECHAT_RESPONDER_TOKEN"]
check("no token allowed (phased)", bridge_common.check_lease_fence())
check("release", responder_lease.release(b["token"])[0] == 0)

# --- P0-4 capped notice once ---
for _ in range(3):
    assert self_heal.escalation("claim", "responder_down") == 0
import io
from contextlib import redirect_stdout
buf = io.StringIO()
with redirect_stdout(buf):
    rc = self_heal.escalation("claim", "responder_down")
first = json.loads(buf.getvalue())
buf = io.StringIO()
with redirect_stdout(buf):
    rc2 = self_heal.escalation("claim", "responder_down")
second = json.loads(buf.getvalue())
check("capped notice once per episode",
      rc == 3 and first["notice_once"] is True
      and rc2 == 3 and second["notice_once"] is False
      and second["notice"] is None)
self_heal.escalation("reset", "responder_down")
check("reset clears capped episode",
      self_heal.escalation("claim", "responder_down") == 0)

# run_log accumulated stage/approval/lease lines, no private text
lines = [json.loads(l) for l in open(os.environ["WECHAT_RUN_LOG"])]
events = {(l["event"], l["result"]) for l in lines}
check("run_log hot-path events present",
      ("task_stage", "ok") in events
      and ("approval", "expected") in events
      and ("approval", "detected") in events
      and ("responder_lease", "acquired") in events, events)
raw = open(os.environ["WECHAT_RUN_LOG"]).read()
check("run_log has no private text", "private" not in raw)

print("ALL FRAMEWORK P0 TESTS PASSED (%d checks)" % len(PASS))
