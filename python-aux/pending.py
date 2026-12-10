#!/usr/bin/env python3
"""Cross-session delegation pending list (the operator 2026-12-08).
  pending.py add <description>   # prints id
  pending.py list                # active items, one per line
  pending.py done <id>
Active items live in state/pending-delegations.jsonl; the watcher wakes
the responder periodically while any are active so side-chat results
get picked up without blocking other messages.
"""
import json, os, sys, uuid
from datetime import datetime, timezone
BASE = os.path.expanduser("~/workspace/wechat-bridge")
PATH = f"{BASE}/state/pending-delegations.jsonl"

def load():
    out = []
    try:
        with open(PATH, encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try: out.append(json.loads(line))
                    except Exception: pass
    except FileNotFoundError:
        pass
    return out

def save(items):
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    fd = os.open(PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        for r in items:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.chmod(PATH, 0o600)

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    items = load()
    if cmd == "add":
        rec = {"id": uuid.uuid4().hex[:8], "desc": " ".join(sys.argv[2:]),
               "ts": datetime.now(timezone.utc).isoformat()}
        items.append(rec); save(items); print(rec["id"])
    elif cmd == "list":
        for r in items:
            print(r["id"], r.get("desc", ""))
        if not items: print("NONE")
    elif cmd == "done" and len(sys.argv) > 2:
        save([r for r in items if r.get("id") != sys.argv[2]]); print("DONE")
    else:
        print("FAIL usage"); sys.exit(1)

if __name__ == "__main__":
    main()
