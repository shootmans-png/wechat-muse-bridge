#!/usr/bin/env python3
"""One-line summary of unfinished registry tasks (reconciliation
checkpoint: responder runs this every wake / before replying).
Shows stage + executor so stuck stages are visible at a glance.

  task_status.py
  # 任务 3 未完：queued 1（wx-...-a1b2，12 分钟前），running 1（...，心跳 2 分钟前），waiting_approval 1（...，等 Bruce 点卡）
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
    descs = []
    for task in tasks:
        stage = task.get("stage") or task.get("status") or "?"
        stage_at = task.get("stage_at") or {}
        ref = (_parse_ts(stage_at.get(stage))
               or _parse_ts(task.get("last_heartbeat"))
               or _parse_ts(task.get("created_at")))
        extra = ""
        if stage == "result_ready" and "reported" not in stage_at:
            extra = "，未报Bruce"
        elif stage == "waiting_approval":
            extra = "，等 Bruce 点卡" + (
                "" if task.get("approval_notified_at") else "（未通知！）")
        descs.append("%s[%s/%s，%s%s]" % (
            task.get("task_id", "?"), task.get("executor") or "?",
            stage, _ago(ref, now), extra))
    return "任务 %d 未完：%s" % (len(tasks), "；".join(descs))


def main():
    print(summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
