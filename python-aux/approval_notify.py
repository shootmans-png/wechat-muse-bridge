#!/usr/bin/env python3
"""Approval pre-registration gate + detection fallback (framework
tuning P0-2, Bruce confirmed 2026-12-12).

Honest premise: bridge scripts cannot intercept the moment Muse
shows an approval card. So: register BEFORE, detect AFTER.

  approval_notify.py expect --what "<card>" --message-id <id>
                     [--task <task_id>]
      Gate for known card-triggering actions (git push, external
      send, delete, payment, connector write, risky exec): FIRST
      record the expectation, send Bruce a WeChat notice via
      followup_send ("接下来会弹 X 卡，请在 Muse App 点一下"),
      mark the registry ticket waiting_approval + notified.
      Exit 0 = notified, caller may proceed. Send failure = exit 2,
      caller must NOT proceed (never a silent card). Re-running the
      same task+what while waiting returns ALREADY-NOTIFIED, no
      duplicate WeChat.
  approval_notify.py detected --what "<card>" --message-id <id>
                     [--task <task_id>] [--approval-id <id>]
      Detection fallback: responder's per-round reconciliation checks
      permissions.list_pending; a pending card with no registry entry
      is registered here (flagged unregistered_detected) and Bruce is
      notified immediately. Already-registered cards are a no-op.
  approval_notify.py list          # waiting approvals (reconcile view)
  approval_notify.py stale         # waiting >5 min (reminder due)
  approval_notify.py remind        # WeChat-remind stale ones once/5min
  approval_notify.py done [--task <id>] [--id <approval_id>]
      Bruce tapped; mark done, ticket back to running
      (approval_done), caller continues the original task.

Registry: state/approval-registry.json (atomic, 0600, flock).
Env: WECHAT_STATE_DIR, WECHAT_TASKS_DIR (tests);
WECHAT_APPROVAL_SEND_CMD replaces followup_send (offline tests --
must accept <message_id> argv + text on stdin, print SENT);
WECHAT_APPROVAL_DRY_RUN=1 records without sending (marked dry_run;
never use live -- the gate exists to notify Bruce).
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
STATE_DIR = os.environ.get("WECHAT_STATE_DIR") or os.path.join(BASE, "state")
REGISTRY = os.path.join(STATE_DIR, "approval-registry.json")
STALE_SECS = int(os.environ.get("WECHAT_APPROVAL_STALE_SECS") or 300)
sys.path.insert(0, BASE)
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None


def _now():
    return datetime.now(timezone.utc)


def _iso(dt=None):
    return (dt or _now()).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z")


def _parse(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def _load():
    try:
        with open(REGISTRY, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(
                data.get("approvals"), list):
            return data
    except Exception:
        pass
    return {"approvals": []}


def _save(data):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = "%s.tmp.%d" % (REGISTRY, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, REGISTRY)
    os.chmod(REGISTRY, 0o600)


class _RegistryLock:
    def __enter__(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.fd = os.open(REGISTRY + ".lock",
                          os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
        return False


def _send_notice(message_id, text):
    """WeChat notice via followup_send. True iff SENT/ALREADY-SENT."""
    if os.environ.get("WECHAT_APPROVAL_DRY_RUN") == "1":
        return True
    cmd = os.environ.get("WECHAT_APPROVAL_SEND_CMD")
    argv = ([cmd] if cmd else
            ["python3", os.path.join(BASE, "followup_send.py")])
    try:
        r = subprocess.run(argv + [str(message_id)], input=text,
                           capture_output=True, text=True, timeout=130)
    except Exception:
        return False
    return (r.stdout or "").strip() in ("SENT", "ALREADY-SENT")


def _advance_task(task_id, stage, approval_what=None, notified=False):
    if not task_id:
        return
    try:
        import task_advance
        import task_submit
        task_advance.advance(task_id, stage, no_typing=True,
                             approval_what=approval_what)
        if notified:
            task = task_submit.load_task(task_id)
            if task is not None:
                task["approval_notified_at"] = _iso()
                task_submit.save_task(task)
    except Exception:
        pass  # registry entry is the record; ticket sync best-effort


def expect(what, message_id, task_id=None, detected=False,
           approval_id=None):
    """Pre-register (or register a detected unregistered card) and
    notify Bruce. Returns (exit_code, payload)."""
    with _RegistryLock():
        data = _load()
        for rec in data["approvals"]:
            if rec.get("status") != "waiting":
                continue
            same = (approval_id and rec.get("approval_id") == approval_id) \
                or (rec.get("what") == what
                    and rec.get("task_id") == task_id)
            if same:
                return 0, {"ok": True, "result": "ALREADY-NOTIFIED",
                           "id": rec["id"], "task_id": task_id}
        rec = {"id": uuid.uuid4().hex[:12], "what": what,
               "task_id": task_id, "message_id": message_id,
               "approval_id": approval_id,
               "status": "notify_pending",
               "unregistered_detected": bool(detected),
               "created_at": _iso(), "notified_at": None,
               "last_reminded_at": None, "done_at": None,
               "dry_run": os.environ.get(
                   "WECHAT_APPROVAL_DRY_RUN") == "1"}
        data["approvals"].append(rec)
        _save(data)  # expectation on record BEFORE the card can appear
    text = ("接下来会弹审批卡：%s。请在 Muse App 点一下批准，"
            "点了我继续。" % what) if not detected else (
            "检测到一张未预登记的审批卡：%s。请在 Muse App 点一下"
            "批准，点了我继续。" % what)
    sent = _send_notice(message_id, text)
    with _RegistryLock():
        data = _load()
        for r in data["approvals"]:
            if r["id"] == rec["id"]:
                r["status"] = "waiting" if sent else "notify_failed"
                r["notified_at"] = _iso() if sent else None
                rec = r
        _save(data)
    if not sent:
        _log("approval", "notify_fail",
             {"task_id": task_id, "message_id": message_id,
              "stage": "waiting_approval", "actor": "responder"})
        return 2, {"ok": False, "result": "NOTIFY-FAILED", "id": rec["id"],
                   "hint": "do not proceed; Bruce was not notified"}
    _advance_task(task_id, "waiting_approval", approval_what=what,
                  notified=True)
    _log("approval", "detected" if detected else "expected",
         {"task_id": task_id, "message_id": message_id,
          "stage": "waiting_approval", "actor": "responder"})
    return 0, {"ok": True,
               "result": "DETECTED-NOTIFIED" if detected else "NOTIFIED",
               "id": rec["id"], "task_id": task_id}


def done(task_id=None, approval_id=None, rec_id=None):
    with _RegistryLock():
        data = _load()
        hit = None
        for rec in data["approvals"]:
            if rec.get("status") != "waiting":
                continue
            if ((rec_id and rec["id"] == rec_id)
                    or (approval_id
                        and rec.get("approval_id") == approval_id)
                    or (task_id and rec.get("task_id") == task_id)):
                rec["status"] = "done"
                rec["done_at"] = _iso()
                hit = rec
                break
        if hit is None:
            return 1, {"ok": False, "error": "no_waiting_approval"}
        _save(data)
    _advance_task(hit.get("task_id"), "approval_done")
    waited = None
    since = _parse(hit.get("notified_at"))
    if since is not None:
        waited = int((_now() - since).total_seconds() * 1000)
    _log("approval", "done",
         {"task_id": hit.get("task_id"),
          "message_id": hit.get("message_id"),
          "stage": "approval_done", "actor": "responder",
          "duration_ms": waited})
    return 0, {"ok": True, "result": "DONE", "id": hit["id"],
               "task_id": hit.get("task_id")}


def waiting(now=None):
    now = now or _now()
    out = []
    for rec in _load()["approvals"]:
        if rec.get("status") != "waiting":
            continue
        since = _parse(rec.get("notified_at")) or _parse(
            rec.get("created_at"))
        age = int((now - since).total_seconds()) if since else None
        out.append(dict(rec, waiting_secs=age,
                        stale=bool(age is not None and age > STALE_SECS)))
    return out


def remind():
    sent = []
    for rec in waiting():
        if not rec["stale"]:
            continue
        reminded = _parse(rec.get("last_reminded_at"))
        if reminded is not None and (
                _now() - reminded).total_seconds() <= STALE_SECS:
            continue
        if _send_notice(rec["message_id"],
                        "提醒：审批卡还在等你点：%s。请在 Muse App "
                        "点一下，点了我继续。" % rec["what"]):
            with _RegistryLock():
                data = _load()
                for r in data["approvals"]:
                    if r["id"] == rec["id"]:
                        r["last_reminded_at"] = _iso()
                _save(data)
            sent.append(rec["id"])
            _log("approval", "reminded",
                 {"task_id": rec.get("task_id"),
                  "message_id": rec.get("message_id"),
                  "stage": "waiting_approval", "actor": "responder"})
    return 0, {"ok": True, "reminded": sent}


def main(argv=None):
    p = argparse.ArgumentParser(description="Approval gate.")
    sub = p.add_subparsers(dest="cmd")
    for name in ("expect", "detected"):
        sp = sub.add_parser(name)
        sp.add_argument("--what", required=True)
        sp.add_argument("--message-id", required=True)
        sp.add_argument("--task", default=None)
        sp.add_argument("--approval-id", default=None)
    sub.add_parser("list")
    sub.add_parser("stale")
    sub.add_parser("remind")
    dp = sub.add_parser("done")
    dp.add_argument("--task", default=None)
    dp.add_argument("--id", default=None)
    dp.add_argument("--approval-id", default=None)
    a = p.parse_args(argv)
    if a.cmd in ("expect", "detected"):
        try:
            mid = int(a.message_id)
        except ValueError:
            mid = a.message_id
        rc, payload = expect(a.what, mid, task_id=a.task,
                             detected=(a.cmd == "detected"),
                             approval_id=a.approval_id)
    elif a.cmd == "list":
        rc, payload = 0, {"ok": True, "waiting": waiting()}
    elif a.cmd == "stale":
        rc, payload = 0, {"ok": True,
                          "stale": [r for r in waiting() if r["stale"]]}
    elif a.cmd == "remind":
        rc, payload = remind()
    elif a.cmd == "done":
        rc, payload = done(task_id=a.task, approval_id=a.approval_id,
                           rec_id=a.id)
    else:
        p.print_usage(sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
