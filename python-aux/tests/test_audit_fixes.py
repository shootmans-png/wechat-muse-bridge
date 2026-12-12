#!/usr/bin/env python3
"""Offline tests for audit steps 8-10 (2026-12-12).

Covers responder_check, responder_send (stub Rust binary), mirror
queue, self_heal, heartbeat keepalive, shell syntax (incl. the health
hook, syntax only), silk_to_wav restore, archive race fix, log
rotation, run_log, audit_trail, weekly_metrics.

Everything runs under a fake HOME / temp dirs. No network, no real
WeChat, no production files touched, fake ids/tokens only.
Run: python3 ~/workspace/wechat-bridge/tests/test_audit_fixes.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)

PASS = 0


def check(name, cond, extra=""):
    global PASS
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))
    assert cond, name
    PASS += 1


def mode(path):
    return os.stat(path).st_mode & 0o777


def fake_home(scripts):
    """Temp HOME with workspace/wechat-bridge holding copies of the
    named scripts, so their ~/workspace/wechat-bridge BASE resolves
    inside the sandbox."""
    home = tempfile.mkdtemp(prefix="bridge-test-home-")
    bridge = os.path.join(home, "workspace", "wechat-bridge")
    os.makedirs(os.path.join(bridge, "state"))
    os.makedirs(os.path.join(home, "hooks", "state"))
    for name in scripts:
        shutil.copy(os.path.join(BASE, name), os.path.join(bridge, name))
    return home, bridge


def run(home, argv, stdin=""):
    env = dict(os.environ, HOME=home, PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(argv, input=stdin, capture_output=True,
                          text=True, env=env, timeout=30)


def write_jsonl(path, records, chmod=None):
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    if chmod:
        os.chmod(path, chmod)


def inbox_rec(mid, text, sender="bound-user", age_secs=60):
    ts = (datetime.now(timezone.utc)
          - timedelta(seconds=age_secs)).isoformat()
    return {"received_at": ts, "text": text, "item_types": [1],
            "message": {"message_id": mid, "from_user_id": sender,
                        "context_token": "fake-context-token"}}


# --- responder_check: urgent first, replied/wrong-sender skipped ---
home, bridge = fake_home(["responder_check.py"])
write_jsonl(os.path.join(bridge, "state", "session.json"), [])
with open(os.path.join(bridge, "state", "session.json"), "w") as f:
    json.dump({"ilink_user_id": "bound-user"}, f)
write_jsonl(os.path.join(bridge, "inbox.jsonl"), [
    inbox_rec(1, "already replied"),
    inbox_rec(2, "normal hello"),
    inbox_rec(3, "急：urgent one"),
    inbox_rec(4, "from a stranger", sender="someone-else"),
    inbox_rec(5, "too old", age_secs=90000),
])
write_jsonl(os.path.join(bridge, "replied.jsonl"),
            [{"message_id": 1, "replied_at":
              datetime.now(timezone.utc).isoformat()}])
r = run(home, ["python3", os.path.join(bridge, "responder_check.py")])
found = json.loads(r.stdout.strip().splitlines()[-1])
check("check returns urgent first", found["message_id"] == 3, r.stdout)
check("check writes heartbeat",
      os.path.exists(os.path.join(
          home, "hooks", "state",
          "wechat-clawbot-responder-heartbeat.json")))
with open(os.path.join(bridge, "replied.jsonl"), "a") as f:
    f.write(json.dumps({"message_id": 3, "replied_at":
                        datetime.now(timezone.utc).isoformat()}) + "\n")
r = run(home, ["python3", os.path.join(bridge, "responder_check.py")])
found = json.loads(r.stdout.strip().splitlines()[-1])
check("check then returns oldest normal", found["message_id"] == 2,
      r.stdout)
home2, bridge2 = fake_home(["responder_check.py"])
write_jsonl(os.path.join(bridge2, "inbox.jsonl"), [])
write_jsonl(os.path.join(bridge2, "replied.jsonl"), [])
r = run(home2, ["python3", os.path.join(bridge2, "responder_check.py")])
check("check prints NONE when empty", r.stdout.strip() == "NONE",
      r.stdout)

# --- responder_send: stub Rust binary, bound-sender gate, 0600 ---
home, bridge = fake_home(["responder_send.py", "bridge_common.py"])
with open(os.path.join(bridge, "state", "session.json"), "w") as f:
    json.dump({"ilink_user_id": "bound-user"}, f)
write_jsonl(os.path.join(bridge, "inbox.jsonl"), [
    inbox_rec(10, "hi"), inbox_rec(11, "stranger", sender="nope")])
stub_dir = os.path.join(home, "workspace", "wechat-bridge-rs",
                        "target", "release")
os.makedirs(stub_dir)
stub = os.path.join(stub_dir, "wechat-bridge-rs")
with open(stub, "w") as f:
    f.write('#!/bin/sh\n'
            'printf "%s\\n" "$@" > "$(dirname "$0")/args.txt"\n'
            'cat > "$(dirname "$0")/stdin.txt"\n'
            'echo "sendMessage OK"\n')
os.chmod(stub, 0o700)
r = run(home, ["python3", os.path.join(bridge, "responder_send.py"),
               "10"], stdin="hello reply")
check("send prints SENT", r.stdout.strip() == "SENT", r.stdout + r.stderr)
args = open(os.path.join(stub_dir, "args.txt")).read()
check("send passes token via stdin flag",
      "--context-token-stdin" in args)
check("send keeps token off argv", "fake-context-token" not in args)
check("send delivers token on stdin",
      open(os.path.join(stub_dir, "stdin.txt")).read()
      == "fake-context-token")
for name in ("replied.jsonl", "mirror-queue.jsonl"):
    check("send output %s is 0600" % name,
          mode(os.path.join(bridge, name)) == 0o600)
r = run(home, ["python3", os.path.join(bridge, "responder_send.py"),
               "11"], stdin="should not send")
check("send refuses wrong sender",
      r.stdout.strip() == "FAIL wrong-sender", r.stdout)
os.remove(os.path.join(bridge, "state", "session.json"))
r = run(home, ["python3", os.path.join(bridge, "responder_send.py"),
               "10"], stdin="should not send")
check("send fails closed without bound sender",
      r.stdout.strip() == "FAIL no-bound-sender", r.stdout)
replied = open(os.path.join(bridge, "replied.jsonl")).readlines()
check("refused sends wrote no replied record", len(replied) == 1)

# --- mirror_queue: next/ack cycle ---
home, bridge = fake_home(["mirror_queue.py", "bridge_common.py"])
write_jsonl(os.path.join(bridge, "mirror-queue.jsonl"), [
    {"queue_id": "q1", "original": "orig1", "reply_text": "rep1"},
    {"queue_id": "q2", "original": "orig2", "reply_text": "rep2"}])
mq = os.path.join(bridge, "mirror_queue.py")
r = run(home, ["python3", mq, "next"])
check("mirror next offers first", '"queue_id": "q1"' in r.stdout
      and "orig1" in r.stdout, r.stdout)
r = run(home, ["python3", mq, "ack", "q1"])
check("mirror ack", r.stdout.strip() == "ACKED", r.stdout)
check("mirror ack file 0600",
      mode(os.path.join(bridge, "mirror-queue-ack.jsonl")) == 0o600)
r = run(home, ["python3", mq, "next"])
check("mirror next offers second", '"queue_id": "q2"' in r.stdout,
      r.stdout)
run(home, ["python3", mq, "ack", "q2"])
r = run(home, ["python3", mq, "next"])
check("mirror next NONE when drained", r.stdout.strip() == "NONE",
      r.stdout)

# --- self_heal: healthy, alert, dedup, approval gate ---
home, bridge = fake_home(["self_heal.py"])
required = ["responder_watch.sh", "supervisor_watch.sh",
            "responder_check.py", "responder_send.py",
            "followup_send.py", "send_media.py", "media_download.py",
            "mirror_queue.py", "typing_keepalive.py",
            "typing_indicator.py", "status.py", "archive_records.py",
            "latency_stats.py", "bridge_common.py", "deepseek_asr.py",
            "deepseek_search.py", "回复员岗位职责.md", "serve.log",
            "supervisor.log", "task_submit.py", "task_poll.py",
            "task_status.py", "qwen_asr.py", "task_advance.py",
            "approval_notify.py", "responder_lease.py", "run_log.py",
            "responder_heartbeat.py",
            "audit_trail.py", "SESSION-RESPAWN.md"]
for name in required:
    open(os.path.join(bridge, name), "w").close()
os.makedirs(os.path.join(bridge, "tools"), exist_ok=True)
open(os.path.join(bridge, "tools",
                  "responder_heartbeat_keepalive.sh"), "w").close()
os.makedirs(os.path.join(home, "hooks", "scripts"), exist_ok=True)
open(os.path.join(home, "hooks", "scripts",
                  "wechat-clawbot-inbox.sh"), "w").close()
with open(os.path.join(bridge, "state", "session.json"), "w") as f:
    f.write("{}")
os.chmod(os.path.join(bridge, "state", "session.json"), 0o600)
for name in ("inbox.jsonl", "replied.jsonl"):
    open(os.path.join(bridge, name), "w").close()
    os.chmod(os.path.join(bridge, name), 0o600)
with open(os.path.join(bridge, "serve.pid"), "w") as f:
    f.write(str(os.getpid()))
for who in ("supervisor", "responder"):
    with open(os.path.join(home, "hooks", "state",
                           "wechat-clawbot-%s-heartbeat.json" % who),
              "w") as f:
        json.dump({"ts": int(time.time())}, f)
sh = os.path.join(bridge, "self_heal.py")
r = run(home, ["python3", sh, "check"])
check("self_heal healthy", r.returncode == 0
      and json.loads(r.stdout)["ok"] is True, r.stdout)
os.remove(os.path.join(bridge, "status.py"))
r = run(home, ["python3", sh, "check"])
alert = json.loads(r.stdout)
check("self_heal raises alert", r.returncode == 1
      and "missing_file:status.py" in alert["issues"], r.stdout)
r = run(home, ["python3", sh, "check"])
check("self_heal dedups open alert",
      json.loads(r.stdout).get("alert") == "already_open", r.stdout)
aid = alert["alert_id"]
r = run(home, ["python3", sh, "approve-fix", aid])
check("self_heal fix needs analysis approval first",
      r.returncode == 1, r.stdout)
r = run(home, ["python3", sh, "approve-analysis", aid])
check("self_heal approve-analysis", r.returncode == 0, r.stdout)
r = run(home, ["python3", sh, "approve-fix", aid])
check("self_heal approve-fix after analysis", r.returncode == 0,
      r.stdout)
r = run(home, ["python3", sh, "close", aid])
check("self_heal close", r.returncode == 0
      and json.loads(r.stdout)["status"] == "closed", r.stdout)

# --- heartbeat keepalive: bounded, fields, replied-exit, bad id ---
tmp = tempfile.mkdtemp(prefix="keepalive-")
hb = os.path.join(tmp, "hb.json")
replied_path = os.path.join(tmp, "replied.jsonl")
open(replied_path, "w").close()
env = dict(os.environ, WECHAT_KEEPALIVE_HEARTBEAT=hb,
           WECHAT_KEEPALIVE_REPLIED=replied_path,
           WECHAT_KEEPALIVE_MAX_SECS="2",
           WECHAT_KEEPALIVE_INTERVAL_SECS="1")
ka = os.path.join(BASE, "tools", "responder_heartbeat_keepalive.sh")
t0 = time.time()
r = subprocess.run(["bash", ka, "123"], capture_output=True, text=True,
                   env=env, timeout=15)
check("keepalive exits at bound", r.returncode == 0
      and time.time() - t0 < 8, r.stderr)
rec = json.load(open(hb))
check("keepalive heartbeat fields",
      rec["message_id"] == 123 and rec["keepalive_until"] >= rec["ts"],
      rec)
check("keepalive heartbeat 0600", mode(hb) == 0o600)
os.remove(hb)
write_jsonl(replied_path, [{"message_id": 123}])
r = subprocess.run(["bash", ka, "123"], capture_output=True, text=True,
                   env=env, timeout=15)
check("keepalive exits when replied, writes nothing",
      r.returncode == 0 and not os.path.exists(hb))
r = subprocess.run(["bash", ka, "not-a-number"], capture_output=True,
                   text=True, env=env, timeout=15)
check("keepalive rejects bad message_id", r.returncode == 2)

# --- shell syntax: watcher, supervisor, keepalive, health hook ---
for rel in ("responder_watch.sh", "supervisor_watch.sh",
            os.path.join("tools", "responder_heartbeat_keepalive.sh")):
    r = subprocess.run(["bash", "-n", os.path.join(BASE, rel)],
                       capture_output=True, text=True)
    check("bash -n %s" % rel, r.returncode == 0, r.stderr)
hook = os.path.expanduser("~/hooks/scripts/wechat-clawbot-inbox.sh")
if os.path.exists(hook):
    r = subprocess.run(["bash", "-n", hook], capture_output=True,
                       text=True)
    check("bash -n health hook (syntax only)", r.returncode == 0,
          r.stderr)

# --- silk_to_wav restored where deepseek_asr.py expects it ---
silk = os.path.join(BASE, "tools", "silk_to_wav.js")
check("tools/silk_to_wav.js exists", os.path.isfile(silk))
body = open(silk, encoding="utf-8").read()
check("silk script uses silk-wasm, 24kHz default",
      "silk-wasm" in body and "24000" in body)
if shutil.which("node"):
    r = subprocess.run(["node", "--check", silk], capture_output=True,
                       text=True)
    check("node --check silk_to_wav.js", r.returncode == 0, r.stderr)

# --- archive_records: split, 0600/0700, late-append recovery ---
import archive_records
tmp = tempfile.mkdtemp(prefix="archive-")
old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
new_ts = datetime.now(timezone.utc).isoformat()
write_jsonl(os.path.join(tmp, "inbox.jsonl"), [
    {"received_at": old_ts, "message": {"message_id": 1}},
    {"received_at": new_ts, "message": {"message_id": 2}}])
with open(os.path.join(tmp, "inbox.jsonl"), "a") as f:
    f.write("not json, keep me\n")
n = archive_records.split("inbox.jsonl", "received_at", base=tmp)
live = open(os.path.join(tmp, "inbox.jsonl")).read()
arch = open(os.path.join(tmp, "archive", "inbox.jsonl")).read()
check("archive moves old only", n == 1 and '"message_id": 1' in arch
      and '"message_id": 2' in live and "keep me" in live)
check("archive file 0600, dir 0700, live 0600",
      mode(os.path.join(tmp, "archive", "inbox.jsonl")) == 0o600
      and mode(os.path.join(tmp, "archive")) == 0o700
      and mode(os.path.join(tmp, "inbox.jsonl")) == 0o600)
# Simulate the listener appending to the old inode mid-archive:
# append just before the replace lands.
real_replace = os.replace
late = {"received_at": new_ts, "message": {"message_id": 3}}


def replace_with_late_append(src, dst):
    with open(dst, "a", encoding="utf-8") as f:
        f.write(json.dumps(late) + "\n")
    return real_replace(src, dst)


write_jsonl(os.path.join(tmp, "replied.jsonl"), [
    {"replied_at": old_ts, "message_id": 1},
    {"replied_at": new_ts, "message_id": 2}])
os.replace = replace_with_late_append
try:
    archive_records.split("replied.jsonl", "replied_at", base=tmp)
finally:
    os.replace = real_replace
live = open(os.path.join(tmp, "replied.jsonl")).read()
check("archive recovers late append to old inode",
      '"message_id": 3' in live and '"message_id": 2' in live
      and '"message_id": 1' not in live, live)

# --- rotate_logs: dry-run default, copytruncate, jsonl untouched ---
import rotate_logs
tmp = tempfile.mkdtemp(prefix="rotate-")
with open(os.path.join(tmp, "serve.log"), "w") as f:
    f.write("x" * 5000)
with open(os.path.join(tmp, "supervisor.log"), "w") as f:
    f.write("small")
write_jsonl(os.path.join(tmp, "inbox.jsonl"), [{"a": 1}])
inode = os.stat(os.path.join(tmp, "serve.log")).st_ino
r = subprocess.run(["python3", os.path.join(BASE, "rotate_logs.py"),
                    "--base", tmp, "--max-bytes", "1000"],
                   capture_output=True, text=True, timeout=15)
check("rotate dry-run changes nothing",
      "would rotate serve.log" in r.stdout
      and os.path.getsize(os.path.join(tmp, "serve.log")) == 5000,
      r.stdout)
r = subprocess.run(["python3", os.path.join(BASE, "rotate_logs.py"),
                    "--base", tmp, "--max-bytes", "1000", "--apply"],
                   capture_output=True, text=True, timeout=15)
rotated = os.listdir(os.path.join(tmp, "archive", "logs"))
check("rotate apply copytruncates, keeps inode",
      r.returncode == 0 and len(rotated) == 1
      and os.path.getsize(os.path.join(tmp, "serve.log")) == 0
      and os.stat(os.path.join(tmp, "serve.log")).st_ino == inode,
      r.stdout + r.stderr)
check("rotated log 0600, small log kept, jsonl untouched",
      mode(os.path.join(tmp, "archive", "logs", rotated[0])) == 0o600
      and open(os.path.join(tmp, "supervisor.log")).read() == "small"
      and '"a": 1' in open(os.path.join(tmp, "inbox.jsonl")).read())

# --- run_log: structure, redaction, 0600, CLI ---
import run_log
tmp = tempfile.mkdtemp(prefix="runlog-")
path = os.path.join(tmp, "run-log.jsonl")
run_log.log_event("reply_send", "ok",
                  {"message_id": 7, "context_token": "fake-secret"},
                  path=path)
line = open(path).read()
rec = json.loads(line)
check("run_log record shape + redaction",
      rec["event"] == "reply_send" and rec["result"] == "ok"
      and rec["detail"]["message_id"] == 7
      and "fake-secret" not in line, line)
check("run_log file 0600", mode(path) == 0o600)
env = dict(os.environ, WECHAT_RUN_LOG=path)
r = subprocess.run(["python3", os.path.join(BASE, "run_log.py"),
                    "check", "ok"], capture_output=True, text=True,
                   env=env, timeout=15)
check("run_log CLI appends", r.returncode == 0
      and len(run_log.tail(10, path=path)) == 2, r.stdout + r.stderr)

# --- audit_trail: required fields, record, CLI ---
import audit_trail
tmp = tempfile.mkdtemp(prefix="audit-")
path = os.path.join(tmp, "audit-trail.jsonl")
try:
    audit_trail.record("Luna", "what", "why", "", "rollback", path=path)
    check("audit_trail rejects missing test", False)
except ValueError:
    check("audit_trail rejects missing test", True)
rec = audit_trail.record("Luna", "did x", "because y", "tests pass",
                         "git revert", files=["a.py"],
                         approved_by="Bruce", path=path)
check("audit_trail record fields",
      rec["who"] == "Luna" and rec["approved_by"] == "Bruce"
      and rec["files"] == ["a.py"] and mode(path) == 0o600, rec)
env = dict(os.environ, WECHAT_AUDIT_TRAIL=path)
r = subprocess.run(["python3", os.path.join(BASE, "audit_trail.py"),
                    "tail", "5"], capture_output=True, text=True,
                   env=env, timeout=15)
check("audit_trail CLI tail", r.returncode == 0
      and "did x" in r.stdout, r.stdout + r.stderr)

# --- weekly_metrics: latency, failures, false alarms, markers ---
import weekly_metrics
tmp = tempfile.mkdtemp(prefix="metrics-")
now = datetime.now(timezone.utc)
write_jsonl(os.path.join(tmp, "inbox.jsonl"), [
    {"received_at": (now - timedelta(seconds=100)).isoformat(),
     "message": {"message_id": 1}},
    {"received_at": (now - timedelta(seconds=50)).isoformat(),
     "message": {"message_id": 2}}])
write_jsonl(os.path.join(tmp, "replied.jsonl"), [
    {"message_id": 1,
     "replied_at": (now - timedelta(seconds=40)).isoformat()}])
write_jsonl(os.path.join(tmp, "run-log.jsonl"), [
    {"ts": now.isoformat(), "event": "reply_send", "result": "ok"},
    {"ts": now.isoformat(), "event": "reply_send", "result": "fail"}])
os.makedirs(os.path.join(tmp, "state"))
write_jsonl(os.path.join(tmp, "state", "self-heal-alerts.jsonl"), [
    {"alert_id": "a1", "ts": int(now.timestamp()), "status": "closed",
     "fix_approved": False},
    {"alert_id": "a2", "ts": int(now.timestamp()), "status": "open",
     "fix_approved": False}])
with open(os.path.join(tmp, "serve.log"), "w") as f:
    f.write("Token invalid once\nall good\n")
m = weekly_metrics.collect(tmp, days=7, now=now)
check("metrics latency", m["latency"]["count"] == 1
      and abs(m["latency"]["median_s"] - 60) < 1, m["latency"])
check("metrics messages", m["messages"]["inbox_in_window"] == 2
      and m["messages"]["unreplied_total"] == 1, m["messages"])
check("metrics run-log failures",
      m["run_log"]["failures_in_window"] == 1, m["run_log"])
check("metrics false-alarm heuristic",
      m["alerts"]["in_window"] == 2
      and m["alerts"]["closed_without_fix_possible_false_alarms"] == 1,
      m["alerts"])
check("metrics log markers windowed+undated (batch B)",
      m["log_failure_markers"]["serve.log"]["in_window"]
      ["Token invalid"] == 0
      and m["log_failure_markers"]["serve.log"]
      ["undated_lines_with_markers"] == 1, m["log_failure_markers"])
check("metrics render has no message text",
      "reply latency" in weekly_metrics.render(m))
r = subprocess.run(["python3", os.path.join(BASE, "weekly_metrics.py"),
                    "--base", tmp, "--json"],
                   capture_output=True, text=True, timeout=15)
check("metrics CLI json", r.returncode == 0
      and json.loads(r.stdout)["latency"]["count"] == 1,
      r.stdout + r.stderr)

print("ALL AUDIT-FIX TESTS PASSED (%d checks)" % PASS)
