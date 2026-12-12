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
                                Traceback, FAIL) -- whole-file counts,
                                logs carry no per-line dates we trust,
                                so these are labelled lifetime counts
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
    for r in _jsonl(os.path.join(base, "replied.jsonl")):
        if r.get("message_id") is not None:
            replied_ids.add(r["message_id"])
        ts = _parse_ts(r.get("replied_at"))
        if ts and ts >= since:
            replies_in_window += 1
    out["messages"] = {
        "inbox_in_window": inbox_in_window,
        "replies_in_window": replies_in_window,
        "unreplied_total": len(inbox_ids - replied_ids),
    }

    events, failures = {}, 0
    for r in _jsonl(os.path.join(base, "run-log.jsonl")):
        ts = _parse_ts(r.get("ts"))
        if ts and ts < since:
            continue
        key = "%s/%s" % (r.get("event"), r.get("result"))
        events[key] = events.get(key, 0) + 1
        if str(r.get("result", "")).lower() not in ("ok", "success",
                                                    "sent", "done"):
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

    log_failures = {}
    for name in ("serve.log", "supervisor.log"):
        counts = {m: 0 for m in FAIL_MARKERS}
        try:
            with open(os.path.join(base, name), encoding="utf-8",
                      errors="ignore") as f:
                for line in f:
                    for m in FAIL_MARKERS:
                        if m in line:
                            counts[m] += 1
        except FileNotFoundError:
            counts = None
        log_failures[name] = counts
    out["log_failure_markers_lifetime"] = log_failures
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
    for name, counts in m["log_failure_markers_lifetime"].items():
        if counts is None:
            lines.append("%s: missing" % name)
        else:
            lines.append("%s failure markers (lifetime): %s"
                         % (name, ", ".join("%s=%d" % kv
                                            for kv in counts.items())))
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
