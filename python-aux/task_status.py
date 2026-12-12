#!/usr/bin/env python3
"""One-line summary of unfinished WeChat task tickets (coordinator and
main session share this view).

  task_status.py
  # 任务 3 未完：queued 1（wx-...-a1b2，12 分钟前），running 1（...，心跳 2 分钟前），waiting_approval 1（...，等 the operator 点卡）
  # 任务 0 未完
No network, no secrets in logs.
"""
import os
import sys
from datetime import datetime, timezone

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
import task_submit  # noqa: E402


def _parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def _ago(ts, now):
    if ts is None:
        return "时间未知"
    minutes = int((now - ts).total_seconds() // 60)
    if minutes < 1:
        return "刚刚"
    if minutes < 60:
        return "%d 分钟前" % minutes
    hours = minutes // 60
    if hours < 24:
        return "%d 小时前" % hours
    return "%d 天前" % (hours // 24)


def summary(now=None):
    now = now or datetime.now(timezone.utc)
    tasks = [t for t in task_submit.list_tasks()
             if t.get("status") in task_submit.UNFINISHED]
    if not tasks:
        return "任务 0 未完"
    groups = {}
    for task in tasks:
        groups.setdefault(task.get("status"), []).append(task)
    parts = []
    for status in ("queued", "running", "waiting_approval"):
        items = groups.get(status, [])
        if not items:
            continue
        descs = []
        for task in items:
            task_id = task.get("task_id", "?")
            if status == "queued":
                ref = _parse_ts(task.get("created_at"))
                descs.append("%s，%s" % (task_id, _ago(ref, now)))
            elif status == "running":
                ref = _parse_ts(task.get("last_heartbeat")) or _parse_ts(task.get("started_at"))
                descs.append("%s，心跳 %s" % (task_id, _ago(ref, now)))
            else:
                descs.append("%s，等 the operator 点卡" % task_id)
        parts.append("%s %d（%s）" % (status, len(items), "；".join(descs)))
    return "任务 %d 未完：%s" % (len(tasks), "，".join(parts))


def main():
    print(summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
