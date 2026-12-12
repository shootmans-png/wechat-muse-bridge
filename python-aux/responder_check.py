#!/usr/bin/env python3
"""Responder loop check: write heartbeat, print oldest unreplied message or NONE.
Reads only inbox.jsonl / replied.jsonl. Never prints any token.

Message kinds (from item_list types):
- text: plain text message (text field set, no media items).
- voice (type 3): text field carries WeChat's own transcription; that
  text is used directly (Bruce 2026-12-08: WeChat transcription is
  enough). Voice media is NOT downloaded/decoded; no local
  transcription. Empty transcription -> responder asks Bruce to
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

Heartbeat (audit step 5 + heartbeat P1, 2026-12-12): this poll writes
only the SCRIPT signal via responder_heartbeat.watcher_beat --
agent_ts/session_id/stage are preserved untouched and the lease is
checked, never renewed, here. Only the responder agent itself
advances the agent signal / renews the lease (beat).
"""
import json
import os
import subprocess
import time
from datetime import datetime

BASE = os.environ.get("WECHAT_BRIDGE_BASE") or os.path.expanduser(
    "~/workspace/wechat-bridge")
HB = os.environ.get("WECHAT_RESPONDER_HEARTBEAT") or os.path.expanduser(
    "~/hooks/state/wechat-clawbot-responder-heartbeat.json")
import sys as _sys
_sys.path.insert(0, BASE)
_sys.path.insert(0, os.path.expanduser("~/workspace/wechat-bridge"))
try:
    from run_log import log_event_safe as _log
except Exception:  # logging must never break the check loop
    def _log(*a, **k):
        return None

try:
    import responder_heartbeat as _hb
    _hb.watcher_beat(path=HB)
except Exception:
    # Fallback: legacy atomic ts write (never break the check loop).
    try:
        os.makedirs(os.path.dirname(HB), exist_ok=True)
        _hb_tmp = "%s.tmp.%d" % (HB, os.getpid())
        _hb_fd = os.open(_hb_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                         0o600)
        with os.fdopen(_hb_fd, "w", encoding="utf-8") as f:
            json.dump({"ts": int(time.time())}, f)
        os.replace(_hb_tmp, HB)
        os.chmod(HB, 0o600)
    except Exception:
        pass

# P0-4/P1 singleton lease: CHECK fencing only -- the watcher poll
# must not renew the lease (only the responder agent's beat does),
# or an orphaned watcher would mask a dead session forever. A
# fenced-out (superseded) watcher must not deliver messages.
_LEASE_LOST = False
if os.environ.get("WECHAT_RESPONDER_TOKEN"):
    try:
        import responder_lease as _lease
        _rc, _payload = _lease.check()
        _LEASE_LOST = (_rc != 0)
        if _LEASE_LOST:
            _log("responder_lease", "fenced_out",
                 {"stage": "lease", "actor": "watcher"})
    except Exception:
        _LEASE_LOST = False

# Bound sender id (H1): from state/session.json; fall back to the known id
# prefix if the session file cannot be read.
bound = None
try:
    with open(f"{BASE}/state/session.json", encoding="utf-8") as f:
        bound = json.load(f).get("ilink_user_id")
except Exception:
    bound = None

# Incremental scan (Bruce 2026-12-08): remember byte offsets + pending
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
# Deep-opt 2026-12-12: if either record file shrank (archive_records
# rewrote it), BOTH offsets reset. Resetting only the shrunk file
# left a duplicate window: inbox rescanned while replied_ids had
# been pruned (below) and replied_offset still pointed past the
# records that prove those messages were already answered.
_in_off0 = int(_st.get("inbox_offset") or 0)
_rep_off0 = int(_st.get("replied_offset") or 0)
for _p, _o in ((f"{BASE}/inbox.jsonl", _in_off0),
               (f"{BASE}/replied.jsonl", _rep_off0)):
    try:
        if os.path.getsize(_p) < _o:
            _in_off0 = _rep_off0 = 0
            _st = dict(_st, pending_lines=[])
            break
    except OSError:
        pass
replied = set(_st.get("replied_ids") or [])
_new_replied, _rep_off = _read_appended(
    f"{BASE}/replied.jsonl", _rep_off0)
for _line in _new_replied:
    try:
        replied.add(json.loads(_line).get("message_id"))
    except Exception:
        pass
lines = list(_st.get("pending_lines") or [])
_new_inbox, _in_off = _read_appended(f"{BASE}/inbox.jsonl", _in_off0)
lines.extend(_new_inbox)
# Dedupe pending by message_id (first wins): a rescan after a
# shrink/corrupt state must not deliver the same message twice.
_seen_mids = set()
_deduped = []
for _line in lines:
    try:
        _m = (json.loads(_line).get("message") or {}).get("message_id")
    except Exception:
        _m = None
    if _m is not None:
        if _m in _seen_mids:
            continue
        _seen_mids.add(_m)
    _deduped.append(_line)
lines = _deduped
_status = dict(_st.get("message_status") or {})
for _line in _new_inbox:
    try:
        _rec0 = json.loads(_line)
        _msg0 = _rec0.get("message") or {}
        _mid = _msg0.get("message_id")
        if _mid is not None and str(_mid) not in _status:
            _status[str(_mid)] = "new"
            # P0-3: log arrival once (offset advance makes this once-only);
            # bound sender only, IDs only, never text/token.
            if bound and _msg0.get("from_user_id") == bound:
                _log("message_arrived", "ok",
                     {"message_id": _mid, "stage": "new",
                      "actor": "listener"})
    except Exception:
        pass
# Prune pending: replied, wrong sender, older than 24h.
# Batch C ledger split: status is first_replied (a reply went out);
# task closure is the separate closed stage in the task registry --
# the two are no longer conflated in one "replied" marker. Silent
# drops (wrong sender / expired / corrupt) now log one run_log
# message_drop event each (IDs/reason only) so weekly metrics can
# see them; a pruned line leaves pending, so this fires once.
_now = time.time()
_kept = []
for _line in lines:
    try:
        _rec = json.loads(_line)
        _msg = _rec.get("message") or {}
        if _msg.get("message_id") in replied:
            _status[str(_msg.get("message_id"))] = "first_replied"
            continue
        if bound and _msg.get("from_user_id") != bound:
            _log("message_drop", "wrong_sender",
                 {"message_id": _msg.get("message_id"),
                  "stage": "prune", "actor": "responder_check"})
            continue
        _dt = datetime.fromisoformat(
            (_rec.get("received_at") or "").replace("Z", "+00:00"))
        if _now - _dt.timestamp() > 86400:
            _log("message_drop", "expired_24h",
                 {"message_id": _msg.get("message_id"),
                  "stage": "prune", "actor": "responder_check"})
            continue
    except Exception:
        _log("message_drop", "corrupt_line",
             {"stage": "prune", "actor": "responder_check"})
        continue
    _kept.append(_line)
lines = _kept
# Deep-opt 2026-12-12: bound check-state growth. replied_ids /
# message_status previously accumulated every message ever seen
# (29 KB at 631 messages) and the whole file was rewritten on
# every 0.5 s poll. Only pending messages need either: a replied
# id matters only while its inbox line is still pending (pruned
# above in the same pass), message ids never recur, and any
# shrink/corrupt-state rescan rebuilds both from the record files
# (dual-offset reset above). "processing" status (typing) is kept
# even when not pending. In-memory `replied` is untouched, so this
# pass's delivery decision is unchanged.
_pending_mids = set()
for _line in lines:
    try:
        _m = (json.loads(_line).get("message") or {}).get("message_id")
    except Exception:
        _m = None
    if _m is not None:
        _pending_mids.add(_m)
_new_state = {
    "inbox_offset": _in_off, "replied_offset": _rep_off,
    "pending_lines": lines,
    "replied_ids": sorted(r for r in replied
                           if r is not None and r in _pending_mids),
    "message_status": {k: v for k, v in _status.items()
                       if v == "processing"
                       or (k.isdigit() and int(k) in _pending_mids)},
}
_status = _new_state["message_status"]
# Dirty-only write: idle polls (the overwhelming majority) no
# longer rewrite+rename the state file twice a second.
if _new_state != _st:
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        _tmp = "%s.tmp.%d" % (STATE_PATH, os.getpid())
        fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(_new_state, f)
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
    # P0-3: log read transition + media errors (IDs/stage only).
    _prev_status = _status.get(str(found["message_id"]))
    if found.get("media_error"):
        _log("message_media", "fail",
             {"message_id": found["message_id"], "stage": "media_error",
              "actor": "responder_check"})
    elif _prev_status not in ("read", "processing", "replied", "first_replied"):
        _log("message_read", "ok",
             {"message_id": found["message_id"], "stage": "read",
              "actor": "responder"})
    # Only persist the read transition once (deep-opt 2026-12-12):
    # previously this rewrote check-state on every poll while a
    # message was pending and clobbered typing's "processing"
    # status back to "read" each time.
    if _prev_status not in ("read", "processing", "replied", "first_replied"):
        try:
            _st2 = json.load(open(STATE_PATH, encoding="utf-8"))
            _st2.setdefault("message_status", {})[
                str(found["message_id"])] = "read"
            _tmp = "%s.tmp.%d" % (STATE_PATH, os.getpid())
            fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(_st2, f)
            os.replace(_tmp, STATE_PATH)
        except Exception:
            pass
if _LEASE_LOST:
    print(json.dumps({"lease_lost": True}, ensure_ascii=False))
else:
    print(json.dumps(found, ensure_ascii=False) if found else "NONE")
