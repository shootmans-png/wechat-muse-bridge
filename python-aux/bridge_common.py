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
import fcntl, hashlib, json, os, socket, subprocess
from types import SimpleNamespace
from contextlib import contextmanager
BASE = os.environ.get("WECHAT_BRIDGE_BASE") or os.path.expanduser(
    "~/workspace/wechat-bridge")

def check_lease_fence():
    """P0-4 fencing: True if this process may send. A stale presented
    WECHAT_RESPONDER_TOKEN (a newer responder generation holds a
    fresh lease) is refused; no token / no lease is allowed (phased
    enforcement until responder restart acquires a lease)."""
    token = os.environ.get("WECHAT_RESPONDER_TOKEN")
    if not token:
        return True
    try:
        import sys as _sys
        _sys.path.insert(0, BASE)
        _sys.path.insert(0, os.path.expanduser("~/workspace/wechat-bridge"))
        import responder_lease
        rc, _payload = responder_lease.check(token)
        return rc == 0
    except Exception:
        return True  # lease machinery must not break live sends


def bound_sender():
    try:
        with open(f"{BASE}/state/session.json", encoding="utf-8") as f:
            return json.load(f).get("ilink_user_id")
    except Exception:
        return None

def _lines_reverse(path, tail_bytes=262144):
    """Yield lines newest-first, reading only the file tail first.

    The record/duplicate being looked up is almost always recent,
    so the common case reads <=256 KB instead of the whole
    ever-growing jsonl; a miss still scans everything (correctness
    unchanged). The partial first line of the tail chunk is
    yielded with the head part, never truncated-parsed.
    """
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size <= tail_bytes:
            yield from reversed(f.read().decode(
                "utf-8", "replace").splitlines())
            return
        f.seek(size - tail_bytes)
        tail = f.read().decode("utf-8", "replace").splitlines()
        # tail[0] may be a partial line; it belongs to the head scan.
        yield from reversed(tail[1:])
        f.seek(0)
        head = f.read(size - tail_bytes).decode(
            "utf-8", "replace").splitlines()
        # head[-1] + tail[0] is one whole line split by the seek.
        if head and tail:
            head[-1] = head[-1] + tail[0]
        yield from reversed(head)


def find_record(mid):
    # Reverse scan + substring prefilter (deep-opt 2026-12-12): the
    # record being replied to is almost always the newest line, so
    # scanning from the end with a cheap `str(mid) in line` gate
    # before json.loads turns a full-file parse (~13 ms at 631
    # records, growing forever) into ~1 line. Exact id is still
    # verified after parsing, so an id appearing inside another
    # message's text cannot false-match.
    needle = str(mid)
    try:
        for line in _lines_reverse(f"{BASE}/inbox.jsonl"):
            if needle not in line:
                continue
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
    needle = str(mid)
    for name in ("replied.jsonl", "mirror-queue.jsonl"):
        try:
            # Reverse (duplicates are recent) + substring
            # prefilter so a miss parses ~0 lines, not all.
            for line in _lines_reverse(f"{BASE}/{name}"):
                if needle not in line:
                    continue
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

def _send_via_ipc(to, reply_text, context_token, key):
    """Try the serve process's send IPC (state/send.sock).

    Returns a result namespace (returncode/stdout/stderr/transport)
    when the request was handed to serve, or None when connecting
    failed BEFORE any request bytes were written -- only then may
    the caller fall back to the `send` subprocess, because nothing
    was sent. Once the request is written, any failure (timeout,
    closed without reply, explicit error) is returned as a FAIL
    result and NEVER falls back: the reply may already have been
    accepted, and resending would duplicate it. (Same ambiguity
    window as a subprocess timeout today; progress_key chunk-resume
    + exact-duplicate check bound the retry risk.)
    Kill switch: WECHAT_SEND_IPC=0 forces the subprocess path.
    """
    if os.environ.get("WECHAT_SEND_IPC") == "0":
        return None
    sock_path = os.path.join(BASE, "state", "send.sock")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(5)
        try:
            sock.connect(sock_path)
        except OSError:
            return None  # no listener (old serve / stale socket)
        payload = json.dumps(
            {"to": to, "text": reply_text,
             "context_token": context_token or "",
             "progress_key": key}).encode("utf-8") + b"\n"
        try:
            sock.sendall(payload)
        except OSError as e:
            # Bytes may have partially landed; treat as ambiguous.
            return SimpleNamespace(
                returncode=1, transport="ipc",
                stdout="", stderr=f"send ipc write failed (ambiguous, "
                                  f"not retried): {type(e).__name__}")
        sock.settimeout(120)
        buf = b""
        try:
            while b"\n" not in buf and len(buf) <= 65536:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        except OSError as e:
            return SimpleNamespace(
                returncode=1, transport="ipc", stdout="",
                stderr=f"send ipc no reply (ambiguous, not retried): "
                       f"{type(e).__name__}")
        try:
            resp = json.loads(buf.split(b"\n")[0].decode("utf-8"))
        except Exception:
            return SimpleNamespace(
                returncode=1, transport="ipc", stdout="",
                stderr="send ipc bad reply (ambiguous, not retried)")
        if resp.get("ok"):
            return SimpleNamespace(returncode=0, transport="ipc",
                                   stdout="sendMessage OK (ipc)",
                                   stderr="")
        return SimpleNamespace(
            returncode=1, transport="ipc", stdout="",
            stderr="send ipc failed: %s" % str(resp.get("error"))[:300])
    finally:
        sock.close()


def run_rust_send(to, reply_text, context_token, key):
    """Send one reply, reusing the serve connection pool when possible.

    Primary path (2026-12-12, Bruce approved): send IPC to the
    long-running `serve` process (state/send.sock), which sends via
    its pooled HTTP client -- no new process/TLS connection per
    reply. Fallback: the one-shot Rust `send` subprocess, used only
    when the IPC connect fails before any bytes are written (serve
    not yet restarted onto IPC code, socket stale, or
    WECHAT_SEND_IPC=0), so the fallback can never double-send.
    Result carries .transport ("ipc" | "subprocess") for run_log.

    Subprocess compatibility: a not-yet-rebuilt Rust binary rejects
    the unknown --progress-key flag at argument parsing, before any
    network send. Only in that exact case (clap "unexpected
    argument") retry once without the key. Any other failure is
    returned as-is; a possibly-sent message is never retried here.
    The context token goes via IPC payload / stdin, never argv (M1).
    """
    ipc = _send_via_ipc(to, reply_text, context_token, key)
    if ipc is not None:
        return ipc
    env = dict(os.environ)
    env["WECHAT_BRIDGE_DIR"] = BASE
    binary = os.environ.get("WECHAT_BRIDGE_RS_BIN") or os.path.expanduser(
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
    res.transport = "subprocess"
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
