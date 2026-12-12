#!/usr/bin/env python3
"""Cleanup group-2 batches B-E tests (2026-12-12, Bruce approved).
Offline, temp dirs only; never touches live state/WeChat."""
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
PASS = 0


def check(name, cond, extra=""):
    global PASS
    if not cond:
        print("FAIL", name, extra)
        sys.exit(1)
    PASS += 1
    print("PASS", name)


def write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


now = datetime.now(timezone.utc)

# --- Batch B: weekly_metrics dimensions + verdicts ---
import weekly_metrics  # noqa: E402
tmp = tempfile.mkdtemp(prefix="cleanupB-")
write_jsonl(os.path.join(tmp, "inbox.jsonl"), [
    {"received_at": (now - timedelta(seconds=100)).isoformat(),
     "message": {"message_id": 1}}])
write_jsonl(os.path.join(tmp, "replied.jsonl"), [
    {"message_id": 1,
     "replied_at": (now - timedelta(seconds=90)).isoformat()}])
os.makedirs(os.path.join(tmp, "tasks"))
write_jsonl(os.path.join(tmp, "tasks", "t1.json"), [])  # placeholder
with open(os.path.join(tmp, "tasks", "t1.json"), "w") as f:
    json.dump({"task_id": "t1", "status": "done", "stage_at": {
        "dispatched": (now - timedelta(seconds=300)).isoformat(),
        "result_ready": (now - timedelta(seconds=100)).isoformat(),
        "reported": (now - timedelta(seconds=40)).isoformat(),
        "waiting_approval": (now - timedelta(seconds=500)).isoformat(),
        "approval_done": (now - timedelta(seconds=400)).isoformat(),
    }}, f)
write_jsonl(os.path.join(tmp, "mirror-queue.jsonl"), [
    {"queue_id": "q1", "ts": (now - timedelta(seconds=700)).isoformat()},
    {"queue_id": "q2", "ts": now.isoformat()}])
write_jsonl(os.path.join(tmp, "mirror-queue-ack.jsonl"),
            [{"queue_id": "q2"}])
write_jsonl(os.path.join(tmp, "run-log.jsonl"), [
    {"ts": now.isoformat(), "event": "respawn_escalation",
     "result": "claimed"},
    {"ts": now.isoformat(), "event": "message_drop",
     "result": "wrong_sender"}])
with open(os.path.join(tmp, "serve.log"), "w") as f:
    f.write("[%s] Token invalid x\n" % now.isoformat())
    f.write("[%s] Token invalid old\n"
            % (now - timedelta(days=30)).isoformat())
    f.write("FAIL undated\n")
m = weekly_metrics.collect(tmp, days=7, now=now)
check("B task stage durations",
      m["task_stages"]["dispatched_to_result_ready"]["median_s"] == 200
      and m["task_stages"]["result_ready_to_reported"]["median_s"] == 60
      and m["task_stages"]["approval_wait"]["median_s"] == 100,
      m["task_stages"])
check("B mirror backlog age",
      m["mirror_backlog"]["unacked"] == 1
      and abs(m["mirror_backlog"]["oldest_age_s"] - 700) < 2,
      m["mirror_backlog"])
check("B respawns+drops counted",
      m["respawns_in_window"] == 1
      and m["message_drops_in_window"] == 1, m)
check("B log markers windowed",
      m["log_failure_markers"]["serve.log"]["in_window"]
      ["Token invalid"] == 1
      and m["log_failure_markers"]["serve.log"]
      ["undated_lines_with_markers"] == 1, m["log_failure_markers"])
check("B verdicts pass",
      m["verdicts"] == {"first_reply_p90": "pass",
                        "result_to_report_p90": "pass"}, m["verdicts"])
check("B render verdicts", "verdicts:" in weekly_metrics.render(m))

# --- Batch B: self_heal extra_detect ---
import self_heal  # noqa: E402
tmp2 = tempfile.mkdtemp(prefix="cleanupB-sh-")
os.makedirs(os.path.join(tmp2, "state"))
with open(os.path.join(tmp2, "state", "last-poll.json"), "w") as f:
    json.dump({"ts_unix": time.time() - 1000}, f)
write_jsonl(os.path.join(tmp2, "mirror-queue.jsonl"), [
    {"queue_id": "q9",
     "ts": (now - timedelta(seconds=3600)).isoformat()}])
with open(os.path.join(tmp2, "state", "typing-123.pid"), "w") as f:
    f.write("999999")
write_jsonl(os.path.join(tmp2, "run-log.jsonl"), [
    {"ts": now.isoformat(), "event": "x",
     "result": "fail" if i < 5 else "ok"} for i in range(10)])
_old_base = self_heal.BASE
self_heal.BASE = tmp2
try:
    issues = self_heal.extra_detect()
finally:
    self_heal.BASE = _old_base
check("B self_heal 4 detections",
      set(issues) == {"last_poll_stalled", "mirror_backlog_stale",
                      "typing_orphan_dead_pid",
                      "run_log_failure_rate_high"}, issues)

print("ALL CLEANUP GROUP2 TESTS PASSED (%d checks so far)" % PASS)

# --- Batch C: archive expansion + token redaction ---
import archive_records  # noqa: E402
tmp3 = tempfile.mkdtemp(prefix="cleanupC-")
old_ts = (now - timedelta(days=40)).isoformat()
write_jsonl(os.path.join(tmp3, "inbox.jsonl"), [
    {"received_at": old_ts, "context_token": "SECRETX",
     "message": {"message_id": 1, "context_token": "SECRETY"}},
    {"received_at": now.isoformat(), "message": {"message_id": 2}}])
n = archive_records.split("inbox.jsonl", "received_at", base=tmp3)
arch = open(os.path.join(tmp3, "archive", "inbox.jsonl")).read()
check("C archived token redacted",
      n == 1 and "SECRETX" not in arch and "SECRETY" not in arch
      and "<redacted>" in arch, arch)
write_jsonl(os.path.join(tmp3, "mirror-queue.jsonl"), [
    {"queue_id": "a", "ts": old_ts}, {"queue_id": "b",
                                     "ts": now.isoformat()}])
check("C mirror archive split",
      archive_records.split("mirror-queue.jsonl", "ts", base=tmp3) == 1)
os.makedirs(os.path.join(tmp3, "tasks"))
with open(os.path.join(tmp3, "tasks", "old.json"), "w") as f:
    json.dump({"task_id": "old", "status": "done",
               "created_at": old_ts}, f)
with open(os.path.join(tmp3, "tasks", "old.result.json"), "w") as f:
    json.dump({"status": "done"}, f)
with open(os.path.join(tmp3, "tasks", "live.json"), "w") as f:
    json.dump({"task_id": "live", "status": "running",
               "created_at": old_ts}, f)
check("C done old task archived, running kept",
      archive_records.archive_tasks(base=tmp3) == 1
      and os.path.exists(os.path.join(tmp3, "archive", "tasks",
                                      "old.result.json"))
      and os.path.exists(os.path.join(tmp3, "tasks", "live.json")))
os.makedirs(os.path.join(tmp3, "media"))
mp = os.path.join(tmp3, "media", "old.bin")
open(mp, "w").write("x")
os.utime(mp, (time.time() - 40 * 86400,) * 2)
open(os.path.join(tmp3, "media", "new.bin"), "w").write("y")
check("C old media archived",
      archive_records.archive_media(base=tmp3) == 1
      and os.path.exists(os.path.join(tmp3, "archive", "media",
                                      "old.bin"))
      and os.path.exists(os.path.join(tmp3, "media", "new.bin")))
print("CLEANUP C OK (%d checks so far)" % PASS)

# --- Batch D: state snapshot/restore, ticket rule fields ---
import state_snapshot  # noqa: E402
tmp4 = tempfile.mkdtemp(prefix="cleanupD-")
os.makedirs(os.path.join(tmp4, "state"))
open(os.path.join(tmp4, "state", "a.json"), "w").write("{}")
open(os.path.join(tmp4, "state", "send.sock"), "w").write("")
open(os.path.join(tmp4, "state", "x.lock"), "w").write("")
snap = state_snapshot.snapshot(base=tmp4)
check("D snapshot excludes sock/lock",
      snap["files"] == ["a.json"], snap)
target = os.path.join(tmp4, "restored")
out = state_snapshot.restore(snap["snapshot"], target)
check("D restore drill", out["ok"] and out["files"] == ["a.json"], out)
check("D restore refuses non-empty",
      not state_snapshot.restore(snap["snapshot"], target)["ok"])

os.environ["WECHAT_TASKS_DIR"] = tempfile.mkdtemp(prefix="cleanupD-t-")
os.environ["WECHAT_DISABLE_TYPING"] = "1"
import importlib  # noqa: E402
import task_submit  # noqa: E402
import task_advance  # noqa: E402
importlib.reload(task_submit)
importlib.reload(task_advance)
r = task_submit.submit("999", "查", executor="responder",
                       require_triple_search=True, require_score=True)
tid = r["task_id"]
for stage, kw in (("dispatched", {}), ("result_ready", {"note": "x"}),
                  ("verified", {"note": "checked"}),
                  ("reported", {}), ("typing_off", {})):
    rc, payload = task_advance.advance(tid, stage, actor="subagent",
                                       no_typing=True, **kw)
    assert rc == 0, (stage, payload)
rc, payload = task_advance.advance(tid, "closed", actor="subagent",
                                   no_typing=True)
check("D close refused without triple/score",
      rc == 2 and "triple_search" in payload["missing_stages"]
      and "score" in payload["missing_stages"], payload)
rc, payload = task_advance.advance(
    tid, "closed", actor="subagent", no_typing=True,
    triple_search_done="own-search,google,deepseek", score="3,4")
check("D close ok after filling", rc == 0, payload)
t = task_submit.load_task(tid)
check("D fields stored",
      t["triple_search"]["sources"] == ["own-search", "google",
                                        "deepseek"]
      and t["score"]["difficulty"] == 3, t)
print("CLEANUP D OK (%d checks so far)" % PASS)

# --- Batch E: mirror batch drain ---
import shutil  # noqa: E402
import subprocess  # noqa: E402
tmp5 = tempfile.mkdtemp(prefix="cleanupE-")
for name in ("mirror_queue.py", "bridge_common.py"):
    shutil.copy(os.path.join(BASE, name), tmp5)
src = open(os.path.join(tmp5, "mirror_queue.py")).read().replace(
    'BASE = os.path.expanduser("~/workspace/wechat-bridge")',
    "BASE = %r" % tmp5)
open(os.path.join(tmp5, "mirror_queue.py"), "w").write(src)
write_jsonl(os.path.join(tmp5, "mirror-queue.jsonl"), [
    {"queue_id": "q%d" % i, "original": "o%d" % i,
     "reply_text": "r%d" % i, "ts": now.isoformat()}
    for i in range(5)])
mq = os.path.join(tmp5, "mirror_queue.py")
out = subprocess.run(["python3", mq, "next-batch"],
                     capture_output=True, text=True).stdout
check("E next-batch shows all 5", out.count("微信新消息") == 5, out)
out = subprocess.run(["python3", mq, "pending"],
                     capture_output=True, text=True).stdout
check("E pending counts 5", json.loads(out)["unacked"] == 5, out)
out = subprocess.run(["python3", mq, "ack-batch", "q0", "q1", "q2",
                      "q3", "q4"], capture_output=True, text=True).stdout
check("E ack-batch", out.strip() == "ACKED 5", out)
out = subprocess.run(["python3", mq, "next-batch"],
                     capture_output=True, text=True).stdout
check("E drained", out.strip() == "NONE", out)
print("ALL CLEANUP GROUP2 TESTS PASSED (%d checks)" % PASS)
