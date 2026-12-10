#!/usr/bin/env python3
"""Archive inbox/replied records older than 30 days into archive/.
Keeps live files small; archived records retained, never deleted.
Run manually or monthly. Prints counts only."""
import json, os
from datetime import datetime, timezone, timedelta
BASE = os.path.expanduser("~/workspace/wechat-bridge")
cutoff = datetime.now(timezone.utc) - timedelta(days=30)
def split(name, ts_key):
    path = f"{BASE}/{name}"
    if not os.path.exists(path):
        return 0
    keep, old = [], []
    for line in open(path, encoding="utf-8"):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            ts = r.get(ts_key) or r.get("received_at") or ""
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            (old if dt < cutoff else keep).append(line)
        except Exception:
            keep.append(line)
    if old:
        os.makedirs(f"{BASE}/archive", exist_ok=True)
        with open(f"{BASE}/archive/{name}", "a", encoding="utf-8") as f:
            f.writelines(old)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(keep)
        os.replace(path + ".tmp", path)
    return len(old)
print("archived inbox", split("inbox.jsonl", "received_at"),
      "replied", split("replied.jsonl", "replied_at"))
