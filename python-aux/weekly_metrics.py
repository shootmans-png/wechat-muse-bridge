#!/usr/bin/env python3
"""Weekly bridge metrics (audit step 10): numbers decide whether a
change improved things.

Offline, read-only, counts only -- never prints message text, ids, or
tokens. Sources, all optional (missing file = reported as no data):
  inbox.jsonl / replied.jsonl   reply latency (via latency_stats)
  run-log.jsonl                 structured events (run_log.py), if any
  state/self-heal-alerts.jsonl  alerts raised in window; an alert that
                                was closed with no fix recorded counts
                                as a possible false alarm (heuristic,
                                labelled as such)
  serve.log / supervisor.log    failure markers (Token invalid,
                                Traceback, FAIL) counted IN WINDOW by
                                the [ISO ts] line prefix where present
                                (cleanup batch B); unprefixed lines are
                                reported separately, not mixed in
  tasks/*.json                  stage durations (dispatched->
                                result_ready, result_ready->reported),
                                approval wait (waiting_approval->
                                approval_done)
  mirror-queue(+ack).jsonl      unacked backlog count + oldest age
  run-log.jsonl                 respawn claims, message drops

Verdict lines (cleanup batch B, Bruce-approved plan): first-reply
p90 <= 30 s; result_ready -> reported p90 <= 120 s. collect() emits
"verdicts" with pass/fail/no_data per line so the evolution loop
step 7 can actually decide.
Usage:
  weekly_metrics.py [--days 7] [--base DIR] [--json]
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
import latency_stats  # noqa: E402

FAIL_MARKERS = ("Token invalid", "Traceback", "FAIL")
THRESHOLDS = {"first_reply_p90_s": 30.0, "result_to_report_p90_s": 120.0}


def _pct(values, q=0.9):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * q))]


def _stats(values):
    if not values:
        return {"count": 0}
    import statistics
    return {"count": len(values),
            "median_s": round(statistics.median(values), 1),
            "p90_s": round(_pct(values), 1),
            "max_s": round(max(values), 1)}


def _parse_ts(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def _jsonl(path):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        yield json.loads(line)
                    except Exception:
                        pass
    except FileNotFoundError:
        return


def collect(base=None, days=7, now=None):
    base = base or BASE
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    out = {"window_days": days, "since": since.isoformat()}

    out["latency"] = latency_stats.compute(base, since=since)

    inbox_ids, inbox_in_window = set(), 0
    for r in _jsonl(os.path.join(base, "inbox.jsonl")):
        mid = (r.get("message") or {}).get("message_id")
        if mid is not None:
            inbox_ids.add(mid)
        ts = _parse_ts(r.get("received_at"))
        if ts and ts >= since:
            inbox_in_window += 1
    replied_ids, replies_in_window = set(), 0
    first_in_window = followup_in_window = 0
    for r in _jsonl(os.path.join(base, "replied.jsonl")):
        if r.get("message_id") is not None:
            replied_ids.add(r["message_id"])
        ts = _parse_ts(r.get("replied_at"))
        if ts and ts >= since:
            replies_in_window += 1
            # Ledger split (batch C); legacy records = first reply.
            if r.get("reply_kind") == "followup":
                followup_in_window += 1
            else:
                first_in_window += 1
    out["messages"] = {
        "inbox_in_window": inbox_in_window,
        "replies_in_window": replies_in_window,
        "first_replied_in_window": first_in_window,
        "followup_in_window": followup_in_window,
        "unreplied_total": len(inbox_ids - replied_ids),
    }

    events, failures = {}, 0
    for r in _jsonl(os.path.join(base, "run-log.jsonl")):
        ts = _parse_ts(r.get("ts"))
        if ts and ts < since:
            continue
        key = "%s/%s" % (r.get("event"), r.get("result"))
        events[key] = events.get(key, 0) + 1
        if str(r.get("result", "")).lower() not in (
                "ok", "success", "sent", "done", "reset", "expected",
                "acquired", "on", "off", "duplicate", "claimed"):
            failures += 1
    out["run_log"] = {"events": events, "failures_in_window": failures}

    alerts, closed_no_fix = 0, 0
    latest = {}
    for r in _jsonl(os.path.join(base, "state",
                                 "self-heal-alerts.jsonl")):
        if r.get("alert_id"):
            latest[r["alert_id"]] = r
    for r in latest.values():
        ts = _parse_ts(r.get("created_at") or r.get("ts"))
        if ts is None and isinstance(r.get("ts"), (int, float)):
            ts = datetime.fromtimestamp(r["ts"], timezone.utc)
        if ts and ts < since:
            continue
        alerts += 1
        if r.get("status") == "closed" and not r.get("fix_approved"):
            closed_no_fix += 1
    out["alerts"] = {"in_window": alerts,
                     "closed_without_fix_possible_false_alarms":
                         closed_no_fix}

    # Window-comparable failure markers (batch B): serve.log lines
    # carry an [ISO ts] prefix; count only in-window lines. Lines
    # without a parseable prefix are counted separately so the two
    # populations never mix (old behaviour was lifetime counts).
    log_failures = {}
    for name in ("serve.log", "supervisor.log"):
        counts = {m: 0 for m in FAIL_MARKERS}
        undated = 0
        try:
            with open(os.path.join(base, name), encoding="utf-8",
                      errors="ignore") as f:
                for line in f:
                    hits = [m for m in FAIL_MARKERS if m in line]
                    if not hits:
                        continue
                    ts = None
                    if line.startswith("[") and "]" in line:
                        ts = _parse_ts(line[1:line.index("]")])
                    if ts is None:
                        undated += 1
                    elif ts >= since:
                        for m in hits:
                            counts[m] += 1
        except FileNotFoundError:
            counts = None
        log_failures[name] = (None if counts is None else
                              {"in_window": counts,
                               "undated_lines_with_markers": undated})
    out["log_failure_markers"] = log_failures

    # Task stage durations + approval wait (batch B).
    exec_durs, report_durs, approval_waits = [], [], []
    tasks_dir = os.path.join(base, "tasks")
    try:
        names = os.listdir(tasks_dir)
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json") or name.endswith(".result.json"):
            continue
        try:
            with open(os.path.join(tasks_dir, name),
                      encoding="utf-8") as f:
                task = json.load(f)
        except Exception:
            continue
        sa = task.get("stage_at") or {}
        def _dur(a, b, sink):
            ta, tb = _parse_ts(sa.get(a)), _parse_ts(sa.get(b))
            if ta and tb and tb >= since and tb >= ta:
                sink.append((tb - ta).total_seconds())
        _dur("dispatched", "result_ready", exec_durs)
        _dur("result_ready", "reported", report_durs)
        _dur("waiting_approval", "approval_done", approval_waits)
    out["task_stages"] = {
        "dispatched_to_result_ready": _stats(exec_durs),
        "result_ready_to_reported": _stats(report_durs),
        "approval_wait": _stats(approval_waits),
    }

    # Mirror backlog age (batch B): unacked queue records.
    acked = {r.get("queue_id") for r in
             _jsonl(os.path.join(base, "mirror-queue-ack.jsonl"))}
    backlog_ages = []
    for r in _jsonl(os.path.join(base, "mirror-queue.jsonl")):
        if r.get("queue_id") in acked:
            continue
        ts = _parse_ts(r.get("ts"))
        if ts:
            backlog_ages.append((now - ts).total_seconds())
    out["mirror_backlog"] = {
        "unacked": len(backlog_ages),
        "oldest_age_s": (round(max(backlog_ages), 1)
                         if backlog_ages else None),
    }

    # Respawn claims + message drops from run log (batch B/C).
    respawns = drops = 0
    for r in _jsonl(os.path.join(base, "run-log.jsonl")):
        ts = _parse_ts(r.get("ts"))
        if ts and ts < since:
            continue
        if (r.get("event") == "respawn_escalation"
                and r.get("result") in ("claimed", "capped")):
            respawns += 1
        if r.get("event") == "message_drop":
            drops += 1
    out["respawns_in_window"] = respawns
    out["message_drops_in_window"] = drops

    # Verdict lines (batch B).
    lat = out["latency"]
    rep = out["task_stages"]["result_ready_to_reported"]
    def _verdict(value, limit):
        if value is None:
            return "no_data"
        return "pass" if value <= limit else "fail"
    out["thresholds"] = THRESHOLDS
    out["verdicts"] = {
        "first_reply_p90": _verdict(
            lat.get("p90_s"), THRESHOLDS["first_reply_p90_s"]),
        "result_to_report_p90": _verdict(
            rep.get("p90_s"), THRESHOLDS["result_to_report_p90_s"]),
    }
    return out


def render(m):
    lat = m["latency"]
    lines = ["WeChat bridge weekly metrics (last %d days, since %s)"
             % (m["window_days"], m["since"])]
    if lat["count"]:
        lines.append("reply latency: n=%d median %.1fs mean %.1fs "
                     "p90 %.1fs max %.0fs"
                     % (lat["count"], lat["median_s"], lat["mean_s"],
                        lat["p90_s"], lat["max_s"]))
    else:
        lines.append("reply latency: no data in window")
    msg = m["messages"]
    lines.append("messages: inbox %d, replies %d (window); "
                 "unreplied total %d"
                 % (msg["inbox_in_window"], msg["replies_in_window"],
                    msg["unreplied_total"]))
    rl = m["run_log"]
    if rl["events"]:
        lines.append("run log events: %s; failures %d"
                     % (", ".join("%s=%d" % kv
                                  for kv in sorted(rl["events"].items())),
                        rl["failures_in_window"]))
    else:
        lines.append("run log: no events in window "
                     "(run_log.py not wired into paths yet, or quiet)")
    al = m["alerts"]
    lines.append("self-heal alerts: %d in window; closed without fix "
                 "(possible false alarms): %d"
                 % (al["in_window"],
                    al["closed_without_fix_possible_false_alarms"]))
    for name, counts in m["log_failure_markers"].items():
        if counts is None:
            lines.append("%s: missing" % name)
        else:
            lines.append(
                "%s failure markers (window): %s; undated %d"
                % (name, ", ".join("%s=%d" % kv for kv in
                                   counts["in_window"].items()),
                   counts["undated_lines_with_markers"]))
    ts_ = m["task_stages"]
    for label, key in (("dispatched->result_ready",
                        "dispatched_to_result_ready"),
                       ("result_ready->reported",
                        "result_ready_to_reported"),
                       ("approval wait", "approval_wait")):
        st = ts_[key]
        lines.append("%s: %s" % (label,
                     ("n=%d median %.0fs p90 %.0fs max %.0fs"
                      % (st["count"], st["median_s"], st["p90_s"],
                         st["max_s"])) if st["count"] else "no data"))
    mb = m["mirror_backlog"]
    lines.append("mirror backlog: %d unacked, oldest age %s"
                 % (mb["unacked"],
                    ("%.0fs" % mb["oldest_age_s"])
                    if mb["oldest_age_s"] is not None else "-"))
    lines.append("respawn claims: %d; message drops: %d (window)"
                 % (m["respawns_in_window"],
                    m["message_drops_in_window"]))
    v, th = m["verdicts"], m["thresholds"]
    lines.append("verdicts: first-reply p90<=%.0fs %s; "
                 "result->report p90<=%.0fs %s"
                 % (th["first_reply_p90_s"], v["first_reply_p90"],
                    th["result_to_report_p90_s"],
                    v["result_to_report_p90"]))
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(prog="weekly_metrics.py")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--base", default=None)
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    m = collect(a.base, a.days)
    print(json.dumps(m, ensure_ascii=False, indent=2) if a.json
          else render(m))
    return 0


if __name__ == "__main__":
    sys.exit(main())
