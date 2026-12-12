#!/usr/bin/env python3
"""Shared helpers for bridge Python tools: bound sender, record lookup,
original display text, and the send-path idempotency primitives
(audit 2026-12-12 step 6). One implementation, used by send paths.

Send idempotency design (step 6):
- A send is a duplicate iff the SAME message_id was already sent with
  the EXACT same reply text (recorded in replied.jsonl by
  responder_send.py, or in mirror-queue.jsonl by either sender).
  Exact duplicates are blocked (``FAIL duplicate`` / ALREADY-SENT,
  nothing is sent again).
- A DIFFERENT text for the same message_id is allowed: that is the
  legitimate progress-reply -> follow-up-reply flow, and also a
  corrected re-reply. Blocking by message_id alone would break it.
- Check + send + record-append run under one exclusive file lock
  (state/send.lock, flock), so two concurrent sender processes cannot
  both pass the check and both send. The lock is held across the
  Rust send (<=120 s timeout); a concurrent sender waits, then sees
  the recorded reply and is blocked if it is an exact duplicate.
- Every replied/mirror append is flushed + fsynced (file and parent
  dir, best-effort) before the sender reports SENT, so a crash right
  after a successful send cannot lose the record and cause a resend.
- progress_key(mid, text, kind) is deterministic for the same
  message+text, so a retry of a >4000-char reply resumes chunking in
  Rust (state/send_progress.json) instead of resending accepted
  chunks; a different text gets a different key and starts fresh.
"""
import fcntl, hashlib, json, os, subprocess
from contextlib import contextmanager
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

# --- Step 6: send idempotency -------------------------------------------

def progress_key(mid, reply_text, kind):
    """Deterministic chunk-resume key for one message+text+kind.

    Same inputs -> same key (retry resumes); different text -> new key
    (follow-up/corrected reply is a fresh send). Contains no secret:
    only the message_id and a truncated SHA-256 of the reply text.
    """
    digest = hashlib.sha256(reply_text.encode("utf-8")).hexdigest()[:16]
    return f"{kind}:{mid}:{digest}"

def already_sent(mid, reply_text):
    """True iff this exact message_id+reply_text was already sent.

    Checks replied.jsonl (responder_send) and mirror-queue.jsonl
    (both senders). Stored reply_text is the stripped text, matching
    what the senders pass here. Unreadable/missing files count as
    "not sent" (the send itself is still gated elsewhere).
    """
    target = reply_text.strip()
    for name in ("replied.jsonl", "mirror-queue.jsonl"):
        try:
            with open(f"{BASE}/{name}", encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if (r.get("message_id") == mid
                            and (r.get("reply_text") or "").strip() == target):
                        return True
        except FileNotFoundError:
            continue
    return False

@contextmanager
def send_lock():
    """Exclusive flock serialising check -> send -> record.

    Held for the whole send; released automatically if the process
    dies (flock is per open-file-description), so a crashed sender
    cannot strand the lock.
    """
    state = f"{BASE}/state"
    os.makedirs(state, exist_ok=True)
    fd = os.open(f"{state}/send.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

def run_rust_send(to, reply_text, context_token, key):
    """Run the Rust `send` with a chunk-resume progress key.

    Compatibility: a not-yet-rebuilt Rust binary rejects the unknown
    --progress-key flag at argument parsing, before any network send.
    Only in that exact case (clap "unexpected argument") retry once
    without the key, so deploying the Python side before the Rust
    rebuild+restart cannot break live replies. Any other failure is
    returned as-is; a possibly-sent message is never retried here.
    The context token goes via stdin, never argv (M1).
    """
    env = dict(os.environ)
    env["WECHAT_BRIDGE_DIR"] = BASE
    binary = os.path.expanduser(
        "~/workspace/wechat-bridge-rs/target/release/wechat-bridge-rs")
    base_cmd = [binary, "send", "--to", to, "--text", reply_text,
                "--context-token-stdin"]
    res = subprocess.run(base_cmd + ["--progress-key", key],
                         input=context_token, capture_output=True,
                         text=True, env=env, timeout=120)
    out = res.stdout + res.stderr
    if res.returncode != 0 and "unexpected argument" in out \
            and "--progress-key" in out:
        res = subprocess.run(base_cmd, input=context_token,
                             capture_output=True, text=True, env=env,
                             timeout=120)
    return res

def append_jsonl_fsync(path, record):
    """Append one JSON line, flush + fsync file and parent dir.

    Keeps the file 0600. Raises on write/fsync failure so the caller
    does not report SENT for an unrecorded send.
    """
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    parent = os.path.dirname(path)
    if parent:
        try:
            dfd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
