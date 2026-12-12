#!/usr/bin/env python3
"""Offline smoke tests for the coordinator task-ticket refactor.
No network, no real WeChat send, no secrets. Fully temp-dir isolated
(audit step 8, 2026-12-12): pending.BASE is redirected too, so the
migrate case archives into the temp dir, never production archive/.
Run: python3 ~/workspace/wechat-bridge/tests/test_task_tickets.py
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
import task_submit
import task_poll
import task_status
import pending


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)) if extra else ""))
    assert cond, name


TMP = tempfile.mkdtemp(prefix="task-tickets-")
task_submit.TASKS_DIR = TMP
task_poll.TASKS_DIR = TMP
task_poll.SEEN_PATH = os.path.join(TMP, "seen.json")
pending.TASKS_DIR = TMP
pending.BASE = TMP  # migrate archives to BASE/archive: keep it in TMP
pending.LEGACY_PATH = os.path.join(TMP, "legacy.jsonl")
pending.MIGRATION_MARK = os.path.join(TMP, "migration.json")

# 1. submit + dedup + atomic write + 0600
r1 = task_submit.submit("7537314605757262600", "查一下埃及客户背景", kind="text")
check("submit creates ticket", r1["task_id"].startswith("wx-7537314605757262600-")
      and not r1["duplicate"], r1)
path = os.path.join(TMP, r1["task_id"] + ".json")
check("ticket file exists", os.path.isfile(path))
check("ticket mode 0600", (os.stat(path).st_mode & 0o777) == 0o600)
with open(path, encoding="utf-8") as f:
    t = json.load(f)
check("verbatim original_text", t["original_text"] == "查一下埃及客户背景")
check("defaults", t["status"] == "queued" and t["timeout_secs"] == 1800
      and t["attempt"] == 1 and t["max_attempts"] == 2)
r2 = task_submit.submit("7537314605757262600", "查一下埃及客户背景")
check("dedup same message_id", r2["duplicate"] and r2["task_id"] == r1["task_id"], r2)
check("dedup leaves one file", len([n for n in os.listdir(TMP) if n.endswith(".json")]) == 1)

# 2. urgent + long timeout
r3 = task_submit.submit("999", "急：报价单", urgent=True, timeout_secs=7200)
with open(os.path.join(TMP, r3["task_id"] + ".json"), encoding="utf-8") as f:
    t3 = json.load(f)
check("urgent + custom timeout", t3["urgent"] is True and t3["timeout_secs"] == 7200)

# 3. progress + result flow (simulate main session writes)
tid = r1["task_id"]
with open(os.path.join(TMP, tid + ".progress.jsonl"), "w", encoding="utf-8") as f:
    f.write(json.dumps({"ts": "2026-12-12T00:50:00Z", "stage": "正在读客户资料", "pct": 40}, ensure_ascii=False) + "\n")
out = task_poll.poll()
check("poll sees new progress", any(e["type"] == "new_progress" and e["task_id"] == tid for e in out["events"]), out)
out2 = task_poll.poll()
check("poll does not re-report progress", not any(e["type"] == "new_progress" for e in out2["events"]), out2)
with open(os.path.join(TMP, tid + ".result.json"), "w", encoding="utf-8") as f:
    json.dump({"task_id": tid, "status": "done", "summary": "客户背景已查完，见报告。", "files": [], "evidence": [], "needs_approval": False, "finished_at": "2026-12-12T01:05:00Z"}, f, ensure_ascii=False)
out3 = task_poll.poll()
check("poll sees new result", any(e["type"] == "new_result" and e["task_id"] == tid for e in out3["events"]), out3)
check("status line counts unfinished", "任务 2 未完" in task_status.summary(), task_status.summary())

# 4. timeout detection (deadline in the past, still queued)
past = task_submit.submit("555", "超时任务", timeout_secs=120)
pp = os.path.join(TMP, past["task_id"] + ".json")
with open(pp, encoding="utf-8") as f:
    tp = json.load(f)
tp["deadline_at"] = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
task_submit.atomic_write_json(pp, tp)
out4 = task_poll.poll()
check("poll detects timeout", any(e["type"] == "timeout" and e["task_id"] == past["task_id"] for e in out4["events"]), out4)

# 5. heartbeat-stale detection (running, heartbeat 20 min old)
hb = task_submit.submit("666", "掉线模拟")
hp = os.path.join(TMP, hb["task_id"] + ".json")
with open(hp, encoding="utf-8") as f:
    th = json.load(f)
th["status"] = "running"
th["started_at"] = (datetime.now(timezone.utc) - timedelta(minutes=20)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
th["last_heartbeat"] = th["started_at"]
task_submit.atomic_write_json(hp, th)
out5 = task_poll.poll()
check("poll detects heartbeat stale", any(e["type"] == "heartbeat_stale" and e["task_id"] == hb["task_id"] for e in out5["events"]), out5)

# 6. pending.py compat: add/list/done
sys.argv = ["pending.py", "add", "兼容测试任务"]
rc = pending.main()
check("pending add returns 0", rc == 0)
sys.argv = ["pending.py", "list"]
rc = pending.main()
check("pending list returns 0", rc == 0)
added = [t for t in task_submit.list_tasks() if t.get("original_text") == "兼容测试任务"]
check("pending add created ticket", len(added) == 1, added)
sys.argv = ["pending.py", "done", added[0]["task_id"]]
rc = pending.main()
check("pending done returns 0", rc == 0)
with open(os.path.join(TMP, added[0]["task_id"] + ".json"), encoding="utf-8") as f:
    check("pending done sets status done", json.load(f)["status"] == "done")

# 7. pending migrate (temp legacy file)
with open(pending.LEGACY_PATH, "w", encoding="utf-8") as f:
    f.write(json.dumps({"id": "abcdef01", "desc": "旧待办迁移测试", "ts": "2026-12-12T00:00:00+00:00"}, ensure_ascii=False) + "\n")
created = pending.migrate()
check("migrate creates legacy ticket", len(created) == 1 and created[0].startswith("wx-legacy-abcdef01-"), created)
check("migrate archives legacy file", not os.path.exists(pending.LEGACY_PATH))
check("migrate archive lands in temp dir, not production",
      any(n.startswith("pending-delegations-")
          for n in os.listdir(os.path.join(TMP, "archive"))))
created2 = pending.migrate()
check("migrate is idempotent", created2 == [], created2)

# 8. watcher pending check (isolated fake HOME)
fake_home = tempfile.mkdtemp(prefix="fake-home-")
bridge = os.path.join(fake_home, "workspace", "wechat-bridge")
os.makedirs(os.path.join(bridge, "tools"), exist_ok=True)
os.makedirs(os.path.join(bridge, "tasks"), exist_ok=True)
with open(os.path.join(bridge, "responder_check.py"), "w", encoding="utf-8") as f:
    f.write('print("NONE")\n')
with open(os.path.join(bridge, "tasks", "wx-1-ab12.json"), "w", encoding="utf-8") as f:
    json.dump({"task_id": "wx-1-ab12", "status": "queued"}, f)
env = dict(os.environ, HOME=fake_home, WECHAT_PENDING_INTERVAL_SECS="1")
r = subprocess.run(["bash", os.path.join(BASE, "responder_watch.sh")],
                   capture_output=True, text=True, env=env, timeout=15)
check("watcher fires pending_check with unfinished task",
      r.stdout.strip() == '{"pending_check": true}', r.stdout + r.stderr)
os.remove(os.path.join(bridge, "tasks", "wx-1-ab12.json"))
r2 = subprocess.run(["timeout", "3", "bash", os.path.join(BASE, "responder_watch.sh")],
                    capture_output=True, text=True, env=env, timeout=15)
check("watcher does not fire pending_check with no unfinished task",
      r2.stdout.strip() == "" and r2.returncode == 124, repr(r2.stdout))

print("ALL SMOKE TESTS PASSED")
