#!/usr/bin/env python3
"""Typing-indicator keepalive for long WeChat tasks.

Usage:
  typing_keepalive.py <message_id> start   # background refresh loop
  typing_keepalive.py <message_id> stop    # stop loop + status 2

Refreshes sendTyping status 1 every 5s (WeChat indicator expires on
its own) until stopped (2h safety cap). State/pid files under state/ 0600.
Prints only TYPING-KEEPALIVE-ON/OFF/FAIL. No secrets on argv/logs;
typing_indicator.py does the bound-sender gate and secret handling.

PID identity (audit step 5, 2026-12-12): stop only kills a PID whose
/proc/<pid>/cmdline is this script's loop for the same message_id. A
stale pidfile pointing at an unrelated live PID (PID reuse) is unlinked
without killing anything and does not block the final status 2. The 2h
cap unlinks the pidfile only if it still records the loop's own PID.
"""
import json
import os
import signal
import subprocess
import sys
import time

BASE = os.environ.get("WECHAT_BRIDGE_BASE") or os.path.expanduser(
    "~/workspace/wechat-bridge")
import sys as _sys
_sys.path.insert(0, BASE)
_sys.path.insert(0, os.path.expanduser("~/workspace/wechat-bridge"))
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None
STATE = os.path.join(BASE, "state")
INTERVAL = 5
MAX_SECONDS = 7200  # renew until stop; 2h safety cap (Bruce 2026-12-08)


def pid_path(mid):
    return os.path.join(STATE, f"typing-{mid}.pid")


def read_pid(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except Exception:
        return None


def pid_is_typing_loop(pid, mid):
    """True only if pid is alive and is this script's loop for mid."""
    if not pid or pid <= 0:
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            parts = [p.decode("utf-8", "replace")
                     for p in f.read().split(b"\0") if p]
    except OSError:
        return False
    return (any(p.endswith("typing_keepalive.py") for p in parts)
            and str(mid) in parts and "loop" in parts)


def unlink_if_own(path, pid):
    if read_pid(path) == pid:
        try:
            os.unlink(path)
        except OSError:
            pass


def loop(mid):
    start = time.time()
    while time.time() - start < MAX_SECONDS:
        try:
            call_indicator(mid, 1)
        except Exception:
            pass
        time.sleep(INTERVAL)
    # Cap reached: remove pidfile only if a newer loop has not replaced it.
    unlink_if_own(pid_path(mid), os.getpid())


def call_indicator(mid, status):
    subprocess.run(
        ["python3", os.path.join(BASE, "typing_indicator.py"),
         str(mid), str(status)],
        capture_output=True, text=True, timeout=30)


def main():
    if len(sys.argv) < 3:
        print("FAIL usage")
        sys.exit(1)
    mid, cmd = sys.argv[1], sys.argv[2]
    if not mid.isdigit():
        print("FAIL bad-message-id")
        sys.exit(1)
    os.makedirs(STATE, exist_ok=True)
    if cmd == "loop":
        loop(mid)
    elif cmd == "start":
        try:
            _sp = os.path.join(BASE, "state/check-state.json")
            _st = json.load(open(_sp, encoding="utf-8"))
            _st.setdefault("message_status", {})[mid] = "processing"
            _tmp = "%s.tmp.%d" % (_sp, os.getpid())
            _fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(_fd, "w", encoding="utf-8") as _f:
                json.dump(_st, _f)
            os.replace(_tmp, _sp)
            os.chmod(_sp, 0o600)
        except Exception:
            pass
        # Reference-counted (Bruce 2026-12-09): each task registers its
        # own loop; the indicator stays while any task is active and
        # only stops when the last task stops.
        stop(mid, quiet=True)
        proc = subprocess.Popen(
            ["python3", os.path.abspath(__file__), mid, "loop"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        _tmp = "%s.tmp.%d" % (pid_path(mid), os.getpid())
        fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(str(proc.pid))
        os.replace(_tmp, pid_path(mid))
        os.chmod(pid_path(mid), 0o600)
        _log("typing", "on", {"message_id": int(mid), "stage": "typing_on",
             "actor": "responder"})
        print("TYPING-KEEPALIVE-ON")
    elif cmd == "stop":
        stop(mid)
        # Only send status 2 when no other task is still typing. A stale
        # pidfile (dead or unrelated PID) is unlinked, never counted.
        remaining = []
        try:
            for name in os.listdir(STATE):
                if name.startswith("typing-") and name.endswith(".pid"):
                    other = name[len("typing-"):-len(".pid")]
                    path = os.path.join(STATE, name)
                    pid = read_pid(path)
                    if pid_is_typing_loop(pid, other):
                        remaining.append(other)
                    else:
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
        except OSError:
            pass
        if not remaining:
            try:
                call_indicator(mid, 2)
            except Exception:
                pass
        _log("typing", "off", {"message_id": int(mid),
             "stage": "typing_off", "actor": "responder"})
        print("TYPING-KEEPALIVE-OFF")
    else:
        print("FAIL unknown-command")
        sys.exit(1)


def stop(mid, quiet=False):
    path = pid_path(mid)
    pid = read_pid(path)
    if pid is None:
        return
    if pid_is_typing_loop(pid, mid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    # Unrelated/dead PID: kill nothing. Either way the pidfile is stale
    # for this message now; unlink only if it still records that PID.
    unlink_if_own(path, pid)


if __name__ == "__main__":
    main()
