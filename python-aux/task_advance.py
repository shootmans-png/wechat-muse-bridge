#!/usr/bin/env python3
"""Stage check-ins for the unified task registry (framework tuning
P0-1, Bruce confirmed 2026-12-12).

  task_advance.py <task_id> <stage> [--note <short>] [--actor responder]
                  [--no-typing] [--approval-what <what>]

Stages: dispatched -> running -> result_ready -> verified -> reported
-> typing_off -> closed, plus waiting_approval / approval_done /
failed / timeout (side stages; the ticket stays unfinished until
closed so nothing falls out of the ledger early).

Hard gates (the 2026-12-12 incident made structural):
- closed refuses until BOTH reported and typing_off are checked in.
- verified requires --note saying what was checked.
- result_ready requires <task_id>.result.json to exist (subagent/main
  executors write it; responder-own work may pass --note instead).
- batch D rule fields: --triple-search-done <sources> and
  --score <difficulty>,<importance> fill the ticket; closed
  refuses while a required triple_search/score is empty.
- typing linkage: dispatched starts typing_keepalive, typing_off
  stops it before recording; a failed stop refuses the check-in.
  --no-typing asserts typing is handled elsewhere / not applicable;
  WECHAT_DISABLE_TYPING=1 disables linkage (offline tests).
Every check-in writes stage_at[stage] on the ticket and one run_log
line (IDs/stage only, never text). Heartbeat P1: a responder-actor
check-in also agent-beats (session_id+stage: dispatching /
collecting / reporting) and renews the lease -- dispatch and result
collection are exactly the moments proving the agent is progressing.
Sub-agent/main actors never beat as the responder. Prints one JSON object; exit 2 on
a refused gate, 1 on usage/not-found. No network except the typing
indicator subprocess it explicitly links.
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
import task_submit  # noqa: E402
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None

STAGES = ("dispatched", "running", "result_ready", "verified",
          "reported", "typing_off", "closed", "waiting_approval",
          "approval_done", "failed", "timeout")
# Stage -> ticket status. Only closed leaves UNFINISHED: a failed /
# timed-out task still owes Bruce a report and a typing-off.
STATUS_FOR = {
    "dispatched": "running", "running": "running",
    "result_ready": "running", "verified": "running",
    "reported": "running", "typing_off": "running",
    "waiting_approval": "waiting_approval",
    "approval_done": "running", "failed": "running",
    "timeout": "running", "closed": "done",
}


def _now_iso():
    return datetime.now(timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


def _typing(task, action):
    """Start/stop typing for the ticket's message. Returns True if the
    linkage ran or was legitimately skipped, False on failure."""
    if os.environ.get("WECHAT_DISABLE_TYPING") == "1":
        return True
    mid = task.get("message_id")
    if not isinstance(mid, int):
        return True  # manual/legacy ticket: no WeChat typing to drive
    cmd = os.environ.get("WECHAT_TYPING_CMD")
    argv = ([cmd] if cmd else
            ["python3", os.path.join(BASE, "typing_keepalive.py")])
    try:
        r = subprocess.run(argv + [str(mid), action],
                           capture_output=True, text=True, timeout=40)
    except Exception:
        return False
    return r.returncode == 0 and "FAIL" not in (r.stdout or "")


def advance(task_id, stage, note=None, actor="responder",
            no_typing=False, approval_what=None,
            triple_search_done=None, score=None):
    """Check in one stage. Returns (exit_code, payload_dict)."""
    if stage not in STAGES:
        return 1, {"ok": False, "error": "bad_stage", "stages": list(STAGES)}
    task = task_submit.load_task(task_id)
    if task is None:
        return 1, {"ok": False, "error": "task_not_found",
                   "task_id": task_id}
    stage_at = dict(task.get("stage_at") or {})
    if task.get("stage") == "closed" and stage != "closed":
        return 2, {"ok": False, "error": "already_closed",
                   "task_id": task_id}
    # --- hard gates ---
    # Batch D: fill rule fields before gates so the closing call
    # itself can satisfy them.
    if triple_search_done:
        ts_rec = dict(task.get("triple_search") or {})
        ts_rec["done"] = True
        ts_rec["sources"] = [x.strip() for x in
                             str(triple_search_done).split(",")
                             if x.strip()]
        task["triple_search"] = ts_rec
    if score:
        try:
            _d, _i = [float(x) for x in str(score).split(",")]
        except Exception:
            return 1, {"ok": False, "error": "bad_score",
                       "hint": "--score difficulty,importance"}
        sc = dict(task.get("score") or {})
        sc["difficulty"], sc["importance"] = _d, _i
        task["score"] = sc
    if stage == "closed":
        missing = [s for s in ("reported", "typing_off")
                   if s not in stage_at]
        ts_rec = task.get("triple_search") or {}
        if ts_rec.get("required") and not ts_rec.get("done"):
            missing.append("triple_search")
        sc = task.get("score") or {}
        if sc.get("required") and (sc.get("difficulty") is None
                                   or sc.get("importance") is None):
            missing.append("score")
        if missing:
            return 2, {"ok": False, "error": "close_gate",
                       "task_id": task_id, "missing_stages": missing,
                       "hint": "report to Bruce, stop typing, fill "
                               "required triple_search/score first"}
    if stage == "verified" and not (note or "").strip():
        return 2, {"ok": False, "error": "verified_needs_note",
                   "task_id": task_id,
                   "hint": "--note what was checked (numbers/files/evidence)"}
    if stage == "result_ready" and task.get("executor") in (
            "subagent", "main"):
        result_path = os.path.join(task_submit.TASKS_DIR,
                                   str(task_id) + ".result.json")
        if not os.path.isfile(result_path):
            return 2, {"ok": False, "error": "result_file_missing",
                       "task_id": task_id,
                       "hint": "executor must write <task_id>.result.json"}
    # --- typing linkage (before recording typing_off) ---
    if not no_typing and stage == "dispatched":
        _typing(task, "start")  # best-effort; dispatch must not block
    if not no_typing and stage == "typing_off":
        if not _typing(task, "stop"):
            return 2, {"ok": False, "error": "typing_stop_failed",
                       "task_id": task_id}
    now = _now_iso()
    stage_at[stage] = now
    task["stage_at"] = stage_at
    task["stage"] = stage
    task["status"] = STATUS_FOR[stage]
    if stage == "dispatched" and not task.get("started_at"):
        task["started_at"] = now
    if stage in ("dispatched", "running", "result_ready"):
        task["last_heartbeat"] = now
    if stage == "waiting_approval" and approval_what:
        task["approval_what"] = approval_what
    if stage == "approval_done":
        task["approval_done_at"] = now
    if note:
        task.setdefault("stage_notes", {})[stage] = str(note)[:500]
    task_submit.save_task(task)
    _log("task_stage", "ok",
         {"task_id": task_id, "message_id": task.get("message_id"),
          "stage": stage, "actor": actor,
          "attempt": task.get("attempt")})
    if actor == "responder":
        try:
            import responder_heartbeat as _hb
            _hb_stage = {
                "dispatched": "dispatching", "running": "handling",
                "result_ready": "collecting", "verified": "collecting",
                "reported": "reporting", "typing_off": "reporting",
                "closed": "idle", "waiting_approval": "waiting_approval",
                "approval_done": "handling", "failed": "handling",
                "timeout": "handling",
            }.get(stage, "handling")
            _hb.beat_if_agent(_hb_stage,
                              message_id=task.get("message_id"),
                              task_id=task_id)
        except Exception:
            pass
    return 0, {"ok": True, "task_id": task_id, "stage": stage,
               "status": task["status"], "stage_at": stage_at}


def main(argv=None):
    p = argparse.ArgumentParser(description="Task stage check-in.")
    p.add_argument("task_id")
    p.add_argument("stage", choices=list(STAGES))
    p.add_argument("--note", default=None)
    p.add_argument("--actor", default="responder")
    p.add_argument("--no-typing", action="store_true")
    p.add_argument("--approval-what", default=None)
    p.add_argument("--triple-search-done", default=None,
                   help="comma-separated sources actually checked")
    p.add_argument("--score", default=None,
                   help="difficulty,importance")
    a = p.parse_args(argv)
    rc, payload = advance(a.task_id, a.stage, note=a.note, actor=a.actor,
                          no_typing=a.no_typing,
                          approval_what=a.approval_what,
                          triple_search_done=a.triple_search_done,
                          score=a.score)
    print(json.dumps(payload, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
