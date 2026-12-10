#!/usr/bin/env python3
"""Reply latency stats from inbox/replied timestamps. Counts only."""
import json, os, statistics
from datetime import datetime
BASE = os.path.expanduser("~/workspace/wechat-bridge")
recv = {}
for line in open(f"{BASE}/inbox.jsonl", encoding="utf-8"):
    try:
        r = json.loads(line)
        recv[(r.get("message") or {}).get("message_id")] = r.get("received_at")
    except Exception:
        pass
lat = []
seen = set()
for line in open(f"{BASE}/replied.jsonl", encoding="utf-8"):
    try:
        r = json.loads(line)
        mid = r.get("message_id")
        if mid in seen or mid not in recv:
            continue
        seen.add(mid)
        a = datetime.fromisoformat(recv[mid].replace("Z", "+00:00"))
        b = datetime.fromisoformat(r["replied_at"].replace("Z", "+00:00"))
        lat.append((b - a).total_seconds())
    except Exception:
        pass
if lat:
    print("回复延迟：共 %d 条，中位 %.1f 秒，平均 %.1f 秒，最慢 %.0f 秒" % (
        len(lat), statistics.median(lat), statistics.mean(lat), max(lat)))
else:
    print("无数据")
