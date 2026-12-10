#!/usr/bin/env python3
"""Shared helpers for bridge Python tools: bound sender, record lookup,
original display text. One implementation, used by send paths."""
import json, os
BASE = os.path.expanduser("~/workspace/wechat-bridge")

def bound_sender():
    try:
        with open(f"{BASE}/state/session.json", encoding="utf-8") as f:
            return json.load(f).get("ilink_user_id")
    except Exception:
        return None

def find_record(mid):
    try:
        with open(f"{BASE}/inbox.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if (r.get("message") or {}).get("message_id") == mid:
                    return r
    except FileNotFoundError:
        pass
    return None

def original_display(rec):
    text = (rec or {}).get("text", "") or ""
    prefix = "[voice transcription] "
    if text.startswith(prefix):
        return text[len(prefix):] + "（语音）"
    if text:
        return text
    types = (rec or {}).get("item_types") or []
    if 2 in types: return "[图片]"
    if 4 in types: return "[文件]"
    if 5 in types: return "[视频]"
    return text
