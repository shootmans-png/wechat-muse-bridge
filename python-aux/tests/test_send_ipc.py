#!/usr/bin/env python3
"""Offline tests for send-IPC fallback semantics (2026-12-12).

bridge_common.run_rust_send must:
- use the serve IPC socket when it answers (transport=ipc, no
  subprocess spawned);
- fall back to the `send` subprocess ONLY when connecting fails
  before any request bytes are written (stale/absent socket), or
  WECHAT_SEND_IPC=0;
- NEVER fall back after the request was written (explicit error,
  closed-without-reply): the reply may already be accepted and a
  fallback resend would duplicate it.
No network, no real WeChat: fake Unix-socket servers + a stub binary.
Run: python3 ~/workspace/wechat-bridge/tests/test_send_ipc.py
"""
import json
import os
import socket
import sys
import tempfile
import threading

TMP = tempfile.mkdtemp(prefix="send-ipc-")
os.makedirs(os.path.join(TMP, "state"))
STUB = os.path.join(TMP, "stub-rs")
STUB_MARK = os.path.join(TMP, "stub-called")
with open(STUB, "w") as f:
    f.write('#!/bin/sh\ntouch "%s"\ncat > /dev/null\necho "sendMessage OK"\n'
            % STUB_MARK)
os.chmod(STUB, 0o700)
os.environ["WECHAT_BRIDGE_BASE"] = TMP
os.environ["WECHAT_BRIDGE_RS_BIN"] = STUB
os.environ.pop("WECHAT_SEND_IPC", None)

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
import bridge_common  # noqa: E402

SOCK = os.path.join(TMP, "state", "send.sock")
FAIL = 0


def check(name, cond, extra=""):
    global FAIL
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)) if extra and not cond else ""))
    if not cond:
        FAIL += 1


def serve_once(handler):
    """One-shot fake IPC server; returns (thread, received list)."""
    if os.path.exists(SOCK):
        os.remove(SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    srv.listen(1)
    received = []

    def run():
        conn, _ = srv.accept()
        data = b""
        while b"\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        received.append(data)
        handler(conn)
        conn.close()
        srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, received


def stub_called():
    return os.path.exists(STUB_MARK)


def clear_stub():
    if os.path.exists(STUB_MARK):
        os.remove(STUB_MARK)


# a. IPC answers ok -> ipc transport, payload shape, no subprocess.
clear_stub()
t, received = serve_once(lambda c: c.sendall(b'{"ok": true}\n'))
res = bridge_common.run_rust_send("u@im.wechat", "hello", "CTX-1",
                                  "reply:1:abc")
t.join(5)
check("ipc ok returncode", res.returncode == 0, res.stderr)
check("ipc ok transport", res.transport == "ipc")
check("ipc ok stdout marker", "sendMessage OK" in res.stdout)
check("ipc ok no subprocess", not stub_called())
payload = json.loads(received[0])
check("ipc payload fields",
      payload == {"to": "u@im.wechat", "text": "hello",
                  "context_token": "CTX-1",
                  "progress_key": "reply:1:abc"}, payload)

# b. IPC explicit error -> FAIL, no fallback.
clear_stub()
t, _ = serve_once(
    lambda c: c.sendall(b'{"ok": false, "error": "ret=-2"}\n'))
res = bridge_common.run_rust_send("u@im.wechat", "hello", "CTX-1", "k")
t.join(5)
check("ipc error returncode", res.returncode == 1)
check("ipc error surfaced", "ret=-2" in res.stderr, res.stderr)
check("ipc error no fallback", not stub_called())

# c. IPC closes without reply after reading request -> ambiguous
# FAIL, and crucially NO fallback resend.
clear_stub()
t, _ = serve_once(lambda c: None)
res = bridge_common.run_rust_send("u@im.wechat", "hello", "CTX-1", "k")
t.join(5)
check("ipc ambiguous returncode", res.returncode == 1)
check("ipc ambiguous labelled", "ambiguous" in res.stderr, res.stderr)
check("ipc ambiguous no fallback", not stub_called())

# d. Stale socket (file exists, nobody listening) -> connect fails
# before any bytes -> subprocess fallback.
clear_stub()
if os.path.exists(SOCK):
    os.remove(SOCK)
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(SOCK)
srv.close()  # leaves stale socket file
res = bridge_common.run_rust_send("u@im.wechat", "hello", "CTX-1", "k")
check("stale socket fallback ok", res.returncode == 0, res.stderr)
check("stale socket transport", res.transport == "subprocess")
check("stale socket stub called", stub_called())

# e. No socket at all -> subprocess fallback.
clear_stub()
os.remove(SOCK)
res = bridge_common.run_rust_send("u@im.wechat", "hello", "CTX-1", "k")
check("no socket fallback ok", res.returncode == 0
      and res.transport == "subprocess" and stub_called())

# f. Kill switch forces subprocess even with a live IPC server.
clear_stub()
t, received = serve_once(lambda c: c.sendall(b'{"ok": true}\n'))
os.environ["WECHAT_SEND_IPC"] = "0"
res = bridge_common.run_rust_send("u@im.wechat", "hello", "CTX-1", "k")
del os.environ["WECHAT_SEND_IPC"]
check("kill switch subprocess", res.returncode == 0
      and res.transport == "subprocess" and stub_called())
check("kill switch ipc untouched", received == [])

print("ALL PASS" if FAIL == 0 else f"{FAIL} FAILURES")
sys.exit(1 if FAIL else 0)
