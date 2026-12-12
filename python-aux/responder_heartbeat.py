#!/usr/bin/env python3
"""Responder heartbeat with agent/script separation (heartbeat P1,
Bruce approved 2026-12-12: "可以的，做下去").

Weakness fixed: the old heartbeat proved only that a script ran.
responder_check (watcher poll) and the detached keepalive rewrote
``ts`` while the responder agent session could be dead, so the hook
saw "healthy" for up to the 1800 s keepalive bound; conversely a
busy agent after a progress reply had no writer and looked down.

One file, two signals (atomic tmp+rename, 0600, flock-guarded):
- agent signal: ``agent_ts`` + ``session_id`` + ``stage`` +
  ``message_id``/``task_id`` + ``seq``. ONLY agent-invoked paths
  advance it: explicit ``beat`` CLI, task_advance (actor=responder:
  dispatch / result collection / reporting), and the senders after a
  successful send. ``seq`` increments only on an agent beat, so
  readers can tell progression from empty spinning.
- script signal: ``ts``/``watcher_ts`` + ``source``
  (agent|watcher|keepalive). The watcher poll and the keepalive may
  refresh this, but they preserve every agent field untouched and
  never renew the singleton lease.

Keepalive cap: the keepalive substitutes for at most
KEEPALIVE_CAP_SECS (600 s) measured from the last AGENT beat (or its
own start for a legacy heartbeat with no agent signal). After that
it stops writing, the heartbeat goes stale, and the alarm can fire
even though the keepalive process itself was healthy.

Down judgement (``assess``): heartbeat age AND the task registry.
- agent beat fresh (<= AGENT_STALE_SECS)          -> alive
- a registry task is progressing (dispatched/running within its
  deadline, waiting_approval notified, result being collected, or
  progress/result file touched recently)         -> alive
- otherwise (agent stale and no task progressing, incl. keepalive
  or watcher still spinning, or lease expired)   -> down, respawn
Legacy heartbeats with no agent signal (pre-restart responder) fall
back to the old ts/keepalive_until rule so the live bridge keeps
working until the responder restarts with the new duties.

Lease: renewed ONLY by an agent beat presenting the holder token
(WECHAT_RESPONDER_TOKEN). Watcher/keepalive never renew; an expired
lease plus a stale agent beat and no progressing task is "truly
gone". The watcher itself is bounded (responder_watch.sh exits with
{"heartbeat_check": true} every WECHAT_WATCHER_MAX_SECS, default
300 s) so an idle responder regularly returns, beats and renews
itself instead of a script doing it forever.

CLI:
  responder_heartbeat.py beat --stage <stage> [--message-id N]
                              [--task-id ID] [--session-id ID]
  responder_heartbeat.py watcher          # script signal only
  responder_heartbeat.py keepalive --message-id N --until TS
  responder_heartbeat.py assess           # JSON verdict, exit 0/3
  responder_heartbeat.py status           # JSON, no secrets
Env: WECHAT_RESPONDER_HEARTBEAT (path), WECHAT_TASKS_DIR,
WECHAT_RESPONDER_SESSION_ID, WECHAT_AGENT_STALE_SECS,
WECHAT_KEEPALIVE_CAP_SECS (clamped to <=600).
"""
import argparse
import fcntl
import json
import os
import sys
import time
from datetime import datetime

BASE = os.path.expanduser("~/workspace/wechat-bridge")
HB_PATH = (os.environ.get("WECHAT_RESPONDER_HEARTBEAT")
           or os.path.expanduser(
               "~/hooks/state/wechat-clawbot-responder-heartbeat.json"))
WATCHER_STALE_SECS = 90
AGENT_STALE_SECS = int(os.environ.get("WECHAT_AGENT_STALE_SECS") or 600)
KEEPALIVE_CAP_SECS = min(
    600, int(os.environ.get("WECHAT_KEEPALIVE_CAP_SECS") or 600))
# A result_ready/verified ticket is "being collected" only briefly;
# older than this the ball is stuck in the responder's court.
COLLECTING_SECS = 300
PROGRESS_FILE_SECS = 1800
UNFINISHED = ("queued", "running", "waiting_approval")

sys.path.insert(0, BASE)
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None


def _path(path=None):
    return path or os.environ.get("WECHAT_RESPONDER_HEARTBEAT") or HB_PATH


def _load(path=None):
    try:
        with open(_path(path), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


class _Lock:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.fd = os.open(self.path + ".lock",
                          os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
        return False


def _save(rec, path=None):
    target = _path(path)
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    tmp = "%s.tmp.%d" % (target, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    os.chmod(target, 0o600)


def _session_id(explicit=None, rec=None):
    if explicit:
        return explicit
    env = os.environ.get("WECHAT_RESPONDER_SESSION_ID")
    if env:
        return env
    # Lease session id (not the token) identifies the generation.
    try:
        import responder_lease
        st = responder_lease.status()
        if st.get("held") and st.get("session_id"):
            return st["session_id"]
    except Exception:
        pass
    if rec and rec.get("session_id"):
        return rec["session_id"]
    return "unleased"


def agent_identity_present():
    """True when this process runs as the responder agent session
    (it carries the session id / lease token). Sub-agents and tests
    without identity must not impersonate the responder's beat."""
    return bool(os.environ.get("WECHAT_RESPONDER_SESSION_ID")
                or os.environ.get("WECHAT_RESPONDER_TOKEN"))


def beat(stage, message_id=None, task_id=None, session_id=None,
         now=None, path=None, renew_lease=True):
    """Agent beat: advance agent_ts/session/stage/seq and, when the
    holder token is presented, renew the singleton lease. This is
    the ONLY lease-renewal path."""
    now = int(time.time() if now is None else now)
    target = _path(path)
    with _Lock(target):
        rec = _load(target)
        rec.update({
            "ts": now,
            "agent_ts": now,
            "session_id": _session_id(session_id, rec),
            "stage": stage,
            "source": "agent",
            "seq": int(rec.get("seq") or 0) + 1,
        })
        if message_id is not None:
            rec["message_id"] = message_id
        if task_id is not None:
            rec["task_id"] = task_id
        _save(rec, target)
    lease = None
    if renew_lease and os.environ.get("WECHAT_RESPONDER_TOKEN"):
        try:
            import responder_lease
            rc, _payload = responder_lease.renew(now=now)
            lease = "renewed" if rc == 0 else "lease_lost"
            if rc != 0:
                _log("responder_lease", "renew_refused",
                     {"stage": stage, "actor": "responder"})
        except Exception:
            lease = "renew_error"
    return {"ok": True, "stage": stage, "session_id": rec["session_id"],
            "seq": rec["seq"], "agent_ts": now, "lease": lease}


def beat_if_agent(stage, message_id=None, task_id=None):
    """Best-effort beat for agent-invoked hot paths; never raises,
    never beats without responder identity."""
    if not agent_identity_present():
        return None
    try:
        return beat(stage, message_id=message_id, task_id=task_id)
    except Exception:
        return None


WATCHER_BEAT_MIN_INTERVAL_SECS = 5


def watcher_beat(now=None, path=None):
    """Script signal from the watcher poll. Preserves every agent
    field; does NOT advance agent_ts and does NOT renew the lease.

    Deep-opt 2026-12-12: throttled to one write per
    WATCHER_BEAT_MIN_INTERVAL_SECS. The watcher polls every 0.5 s
    and every poll previously did a flock + atomic rewrite + fsync
    of the heartbeat; the stale threshold is 90 s, so a 5 s write
    cadence keeps the same liveness semantics at 1/10 the churn.
    A fresh agent/keepalive beat also suppresses the write (its ts
    is already fresh; source is left as the more informative one).
    """
    now = int(time.time() if now is None else now)
    target = _path(path)
    with _Lock(target):
        rec = _load(target)
        try:
            if now - float(rec.get("ts")) < WATCHER_BEAT_MIN_INTERVAL_SECS:
                return rec
        except (TypeError, ValueError):
            pass
        rec.update({"ts": now, "watcher_ts": now, "source": "watcher"})
        rec.setdefault("stage", "polling")
        _save(rec, target)
    return rec


def keepalive_beat(message_id, until, now=None, path=None):
    """One keepalive write. Returns False when the cap is reached
    (agent has not returned within KEEPALIVE_CAP_SECS, or ``until``
    passed) and nothing was written, so the heartbeat can go stale
    and the alarm can fire. Never touches agent fields or the lease."""
    now = int(time.time() if now is None else now)
    target = _path(path)
    with _Lock(target):
        rec = _load(target)
        agent_ts = rec.get("agent_ts")
        if agent_ts is not None:
            try:
                if now - float(agent_ts) >= KEEPALIVE_CAP_SECS:
                    return False
            except (TypeError, ValueError):
                return False
        if now >= int(until):
            return False
        # Responder returned and moved on (different message / idle):
        # this keepalive's job is done.
        if (agent_ts is not None
                and rec.get("message_id") not in (None, message_id)
                and rec.get("source") == "agent"):
            return False
        rec.update({"ts": now, "watcher_ts": now, "source": "keepalive",
                    "keepalive_message_id": message_id,
                    "keepalive_until": int(until)})
        rec.setdefault("message_id", message_id)
        rec.setdefault("stage", "handling")
        _save(rec, target)
    return True


def _parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def task_progress(now=None, tasks_dir=None):
    """Registry half of the down judgement: is any unfinished ticket
    actually progressing (executor working / waiting on Bruce /
    result being collected)? Returns (bool, task_id, why)."""
    now = time.time() if now is None else now
    tasks_dir = (tasks_dir or os.environ.get("WECHAT_TASKS_DIR")
                 or os.path.join(BASE, "tasks"))
    try:
        names = os.listdir(tasks_dir)
    except OSError:
        return False, None, None
    for name in sorted(names):
        if not name.endswith(".json") or name.endswith(".result.json"):
            continue
        try:
            with open(os.path.join(tasks_dir, name),
                      encoding="utf-8") as f:
                task = json.load(f)
        except Exception:
            continue
        if task.get("status") not in UNFINISHED:
            continue
        tid = str(task.get("task_id") or name[:-5])
        stage = task.get("stage")
        stage_at = task.get("stage_at") or {}
        latest_stage = max(
            [t for t in (_parse_iso(v) for v in stage_at.values())
             if t is not None] or [None])
        deadline = _parse_iso(task.get("deadline_at"))
        if stage == "waiting_approval" and task.get(
                "approval_notified_at"):
            return True, tid, "waiting_approval_notified"
        if stage in ("result_ready", "verified", "reported",
                     "typing_off"):
            ref = _parse_iso(stage_at.get(stage)) or latest_stage
            if ref is not None and now - ref <= COLLECTING_SECS:
                return True, tid, "collecting_result"
            continue  # stuck collection: not an excuse
        # dispatched/running/queued/approval_done/failed/timeout:
        # executor presumed working until its deadline.
        if deadline is not None and now <= deadline:
            return True, tid, "executor_within_deadline"
        if deadline is None and latest_stage is not None \
                and now - latest_stage <= PROGRESS_FILE_SECS:
            return True, tid, "recent_stage"
        for suffix in (".progress.jsonl", ".result.json"):
            try:
                mtime = os.path.getmtime(
                    os.path.join(tasks_dir, tid + suffix))
            except OSError:
                continue
            if now - mtime <= PROGRESS_FILE_SECS:
                return True, tid, "recent_progress_file"
    return False, None, None


def assess(now=None, path=None, tasks_dir=None):
    """Down judgement: heartbeat age + task registry (+ lease).
    Returns a JSON-able verdict; ``down`` True means respawn."""
    now = time.time() if now is None else now
    rec = _load(path)
    ts = rec.get("ts")
    agent_ts = rec.get("agent_ts")
    progressing, tid, why = task_progress(now, tasks_dir)
    lease = {}
    try:
        import responder_lease
        lease = responder_lease.status(now=now)
    except Exception:
        lease = {}
    verdict = {
        "down": True, "reason": "no_heartbeat",
        "session_id": rec.get("session_id"),
        "stage": rec.get("stage"), "source": rec.get("source"),
        "seq": rec.get("seq"),
        "heartbeat_age_secs": (int(now - float(ts))
                               if ts is not None else None),
        "agent_age_secs": (int(now - float(agent_ts))
                           if agent_ts is not None else None),
        "task_progressing": progressing, "task_id": tid,
        "task_why": why,
        "lease_held": bool(lease.get("held")),
        "lease_fresh": bool(lease.get("fresh")) if lease else None,
    }
    if agent_ts is None:
        # Legacy heartbeat (pre-restart responder, no agent signal):
        # old rule -- ts fresh and keepalive not over-age.
        if ts is None:
            return verdict
        until = rec.get("keepalive_until")
        if until is not None and now > float(until) + WATCHER_STALE_SECS:
            verdict["reason"] = "keepalive_over_age"
        elif now - float(ts) < WATCHER_STALE_SECS:
            verdict.update(down=False, reason="legacy_fresh")
        elif progressing:
            verdict.update(down=False, reason="task_progressing")
        else:
            verdict["reason"] = "heartbeat_stale_no_task"
        return verdict
    if now - float(agent_ts) <= AGENT_STALE_SECS:
        verdict.update(down=False, reason="agent_fresh")
    elif progressing:
        verdict.update(down=False, reason="task_progressing")
    elif lease.get("held") and not lease.get("fresh"):
        verdict["reason"] = "lease_expired_agent_stale_no_task"
    elif rec.get("source") == "keepalive":
        verdict["reason"] = "keepalive_empty_spin"
    elif rec.get("source") == "watcher":
        verdict["reason"] = "watcher_empty_spin"
    else:
        verdict["reason"] = "agent_stale_no_task"
    return verdict


def main(argv=None):
    p = argparse.ArgumentParser(description="Responder heartbeat (P1).")
    sub = p.add_subparsers(dest="cmd")
    bp = sub.add_parser("beat")
    bp.add_argument("--stage", required=True)
    bp.add_argument("--message-id", type=int, default=None)
    bp.add_argument("--task-id", default=None)
    bp.add_argument("--session-id", default=None)
    sub.add_parser("watcher")
    kp = sub.add_parser("keepalive")
    kp.add_argument("--message-id", type=int, required=True)
    kp.add_argument("--until", type=int, required=True)
    sub.add_parser("assess")
    sub.add_parser("status")
    a = p.parse_args(argv)
    if a.cmd == "beat":
        print(json.dumps(beat(a.stage, message_id=a.message_id,
                              task_id=a.task_id,
                              session_id=a.session_id),
                         ensure_ascii=False))
        return 0
    if a.cmd == "watcher":
        watcher_beat()
        print(json.dumps({"ok": True, "source": "watcher"}))
        return 0
    if a.cmd == "keepalive":
        ok = keepalive_beat(a.message_id, a.until)
        print(json.dumps({"ok": ok,
                          "result": "written" if ok else "cap_reached"}))
        return 0 if ok else 3
    if a.cmd == "assess":
        verdict = assess()
        print(json.dumps(verdict, ensure_ascii=False))
        return 3 if verdict["down"] else 0
    if a.cmd == "status":
        rec = _load()
        rec.pop("token", None)
        print(json.dumps({"ok": True, "heartbeat": rec,
                          "assess": assess()}, ensure_ascii=False))
        return 0
    p.print_usage(sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
