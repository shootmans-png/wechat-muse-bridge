#!/usr/bin/env python3
"""Responder loop check: write heartbeat, print oldest unreplied message or NONE.
Reads only inbox.jsonl / replied.jsonl. Never prints any token.

Message kinds (from item_list types):
- text: plain text message (text field set, no media items).
- voice (type 3): text field carries WeChat's own transcription; that
  text is used directly (the operator 2026-12-08: WeChat transcription is
  enough). Voice media is NOT downloaded/decoded; no local
  transcription. Empty transcription -> responder asks the operator to
  resend as text.
- image (type 2): no text; the image is downloaded + decrypted to a JPEG
  the responder can read.
- file (type 4): downloaded + decrypted under a sanitized name; the
  responder reads it if the format is readable.
- video (type 5): downloaded + decrypted; Luna cannot watch video
  directly, so media_download extracts a first frame + metadata and
  the responder describes it from those, honestly.

Media download is done here (once per new media message) via
media_download.py; it takes ~1-3 s and only runs when a media message
is waiting, so the 2 s poll cadence is unaffected otherwise.

Heartbeat (audit step 5, 2026-12-12): written atomically (tmp+rename,
0600) on every check; readers treat age >= 90 s as stale
(SESSION-RESPAWN.md section 2).
"""
import json
import os
import subprocess
import time
from datetime import datetime

BASE = os.path.expanduser("~/workspace/wechat-bridge")
HB = os.path.expanduser("~/hooks/state/wechat-clawbot-responder-heartbeat.json")

os.makedirs(os.path.dirname(HB), exist_ok=True)
_hb_tmp = "%s.tmp.%d" % (HB, os.getpid())
_hb_fd = os.open(_hb_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(_hb_fd, "w", encoding="utf-8") as f:
    json.dump({"ts": int(time.time())}, f)
os.replace(_hb_tmp, HB)
os.chmod(HB, 0o600)

# Bound sender id (H1): from state/session.json; fall back to the known id
# prefix if the session file cannot be read.
bound = None
try:
    with open(f"{BASE}/state/session.json", encoding="utf-8") as f:
        bound = json.load(f).get("ilink_user_id")
except Exception:
    bound = None

# Incremental scan (the operator 2026-12-08): remember byte offsets + pending
# unreplied lines in state/check-state.json; each check reads only bytes
# appended since last time. First run (no state) scans once to build it.
STATE_PATH = f"{BASE}/state/check-state.json"
def _read_appended(path, offset):
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], offset
    if size < offset:
        offset = 0
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    if not data:
        return [], offset
    if not data.endswith(b"\n"):
        cut = data.rfind(b"\n")
        if cut < 0:
            return [], offset
        data = data[:cut + 1]
    return data.decode("utf-8", "replace").splitlines(), offset + len(data)

try:
    _st = json.load(open(STATE_PATH, encoding="utf-8"))
except Exception:
    _st = {}
replied = set(_st.get("replied_ids") or [])
_new_replied, _rep_off = _read_appended(
    f"{BASE}/replied.jsonl", int(_st.get("replied_offset") or 0))
for _line in _new_replied:
    try:
        replied.add(json.loads(_line).get("message_id"))
    except Exception:
        pass
lines = list(_st.get("pending_lines") or [])
_new_inbox, _in_off = _read_appended(
    f"{BASE}/inbox.jsonl", int(_st.get("inbox_offset") or 0))
lines.extend(_new_inbox)
_status = dict(_st.get("message_status") or {})
for _line in _new_inbox:
    try:
        _mid = (json.loads(_line).get("message") or {}).get("message_id")
        if _mid is not None:
            _status[str(_mid)] = "new"
    except Exception:
        pass
# Prune pending: replied, wrong sender, older than 24h.
_now = time.time()
_kept = []
for _line in lines:
    try:
        _rec = json.loads(_line)
        _msg = _rec.get("message") or {}
        if _msg.get("message_id") in replied:
            _status[str(_msg.get("message_id"))] = "replied"
            continue
        if bound and _msg.get("from_user_id") != bound:
            continue
        _dt = datetime.fromisoformat(
            (_rec.get("received_at") or "").replace("Z", "+00:00"))
        if _now - _dt.timestamp() > 86400:
            continue
    except Exception:
        continue
    _kept.append(_line)
lines = _kept
try:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    _tmp = "%s.tmp.%d" % (STATE_PATH, os.getpid())
    fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"inbox_offset": _in_off, "replied_offset": _rep_off,
                   "pending_lines": lines,
                   "replied_ids": [r for r in replied if r is not None],
                   "message_status": _status}, f)
    os.replace(_tmp, STATE_PATH)
    os.chmod(STATE_PATH, 0o600)
except Exception:
    pass

now = time.time()
found = None
# M2: full scan of inbox.jsonl (file order is oldest first), returning the
# OLDEST unreplied message from the bound sender within 24h. The old
# lines[-5:] window could permanently hide messages once a backlog grew
# past 5 while the responder was busy.
def _urgent(line):
    try:
        t = (json.loads(line).get("text") or "").strip()
    except Exception:
        return 1
    if t.startswith("[voice transcription] "):
        t = t[len("[voice transcription] "):].strip()
    return 0 if t.startswith("急") else 1
lines = sorted(lines, key=_urgent)  # urgent first, stable otherwise
for line in lines:
    try:
        rec = json.loads(line)
    except Exception:
        continue
    msg = rec.get("message") or {}
    mid = msg.get("message_id")
    if mid in replied:
        continue
    frm = msg.get("from_user_id", "")
    if bound:
        if frm != bound:
            continue
    elif not frm.startswith("o9cq8016"):
        continue
    try:
        ra = rec.get("received_at", "")
        dt = datetime.fromisoformat(ra.replace("Z", "+00:00"))
        if now - dt.timestamp() > 86400:
            continue
    except Exception:
        continue
    text = rec.get("text") or ""
    types = rec.get("item_types") or []
    if 2 in types:
        kind = "image"
    elif 3 in types:
        kind = "voice"
    elif 4 in types:
        kind = "file"
    elif 5 in types:
        kind = "video"
    else:
        kind = "text"
    if kind == "text":
        if not text:
            continue
        found = {"message_id": mid, "media_kind": "text", "text": text,
                 "received_at": rec.get("received_at", "")}
        break
    if kind == "voice":
        wt = text
        prefix = "[voice transcription] "
        if wt.startswith(prefix):
            wt = wt[len(prefix):]
        found = {"message_id": mid, "media_kind": "voice",
                 "wechat_text": wt,
                 "received_at": rec.get("received_at", "")}
        break
    # Media message: download + decrypt now so the responder can use it.
    try:
        r = subprocess.run(
            ["python3", f"{BASE}/media_download.py", str(mid)],
            capture_output=True, text=True, timeout=60,
        )
        dl = json.loads(r.stdout.strip()) if r.stdout.strip() else {}
    except Exception:
        dl = {}
    if dl.get("error"):
        found = {"message_id": mid, "media_kind": kind,
                 "received_at": rec.get("received_at", ""),
                 "media_error": dl["error"]}
        break
    if kind == "image":
        found = {"message_id": mid, "media_kind": "image",
                 "media_path": dl.get("path"),
                 "received_at": rec.get("received_at", "")}
    elif kind == "file":
        found = {"message_id": mid, "media_kind": "file",
                 "media_path": dl.get("path"),
                 "file_name": dl.get("file_name"),
                 "size": dl.get("size"),
                 "received_at": rec.get("received_at", "")}
    elif kind == "video":
        found = {"message_id": mid, "media_kind": "video",
                 "media_path": dl.get("path"),
                 "frame_path": dl.get("frame_path"),
                 "metadata": dl.get("metadata"),
                 "size": dl.get("size"),
                 "received_at": rec.get("received_at", "")}
    else:
        found = {"message_id": mid, "media_kind": kind,
                 "received_at": rec.get("received_at", ""),
                 "media_error": "unexpected-kind"}
    break

if found:
    try:
        _st2 = json.load(open(STATE_PATH, encoding="utf-8"))
        _st2.setdefault("message_status", {})[str(found["message_id"])] = "read"
        _tmp = "%s.tmp.%d" % (STATE_PATH, os.getpid())
        fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(_st2, f)
        os.replace(_tmp, STATE_PATH)
    except Exception:
        pass
print(json.dumps(found, ensure_ascii=False) if found else "NONE")
