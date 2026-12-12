#!/usr/bin/env python3
"""Reply latency stats from inbox/replied timestamps. Counts only.

Import-safe since audit step 10 (2026-12-12): compute() is reused by
weekly_metrics.py; running the script keeps the original output.
"""
import json
import os
import statistics
from datetime import datetime

BASE = os.path.expanduser("~/workspace/wechat-bridge")


def _parse_ts(ts):
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))


def latencies(base=None, since=None):
    """First-reply latency in seconds per message_id, oldest inbox
    record wins. `since` (aware datetime) keeps only replies at/after
    it. Missing files yield []."""
    base = base or BASE
    recv = {}
    try:
        with open(os.path.join(base, "inbox.jsonl"),
                  encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    mid = (r.get("message") or {}).get("message_id")
                    if mid is not None and mid not in recv:
                        recv[mid] = r.get("received_at")
                except Exception:
                    pass
    except FileNotFoundError:
        return []
    lat, seen = [], set()
    try:
        with open(os.path.join(base, "replied.jsonl"),
                  encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    mid = r.get("message_id")
                    if mid in seen or mid not in recv:
                        continue
                    seen.add(mid)
                    b = _parse_ts(r["replied_at"])
                    if since is not None and b < since:
                        continue
                    a = _parse_ts(recv[mid])
                    lat.append((b - a).total_seconds())
                except Exception:
                    pass
    except FileNotFoundError:
        return []
    return lat


def compute(base=None, since=None):
    lat = latencies(base, since)
    if not lat:
        return {"count": 0}
    ordered = sorted(lat)
    p90 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]
    return {"count": len(lat), "median_s": statistics.median(lat),
            "mean_s": statistics.mean(lat), "p90_s": p90,
            "max_s": max(lat)}


def main():
    s = compute()
    if s["count"]:
        print("回复延迟：共 %d 条，中位 %.1f 秒，平均 %.1f 秒，最慢 %.0f 秒" % (
            s["count"], s["median_s"], s["mean_s"], s["max_s"]))
    else:
        print("无数据")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
