#!/usr/bin/env python3
"""Typing-indicator keepalive for long WeChat tasks.

Usage:
  typing_keepalive.py <message_id> start   # background refresh loop
  typing_keepalive.py <message_id> stop    # stop loop + status 2

Refreshes sendTyping status 1 every 5s (WeChat indicator expires on
its own) until stopped (2h safety cap). State/pid files under state/ 0600.
Prints only TYPING-KEEPALIVE-ON/OFF/FAIL. No secrets on argv/logs;
typing_indicator.py does the bound-sender gate and secret handling.
"""
import json
import os
import signal
import subprocess
import sys
import time

BASE = os.path.expanduser("~/workspace/wechat-bridge")
STATE = os.path.join(BASE, "state")
INTERVAL = 5
MAX_SECONDS = 7200  # renew until stop; 2h safety cap (the operator 2026-12-08)


def pid_path(mid):
    return os.path.join(STATE, f"typing-{mid}.pid")


def call_indicator(mid, status):
    subprocess.run(
        ["python3", os.path.join(BASE, "typing_indicator.py"),
         str(mid), str(status)],
        capture_output=True, text=True, timeout=30)


def loop(mid):
    start = time.time()
    while time.time() - start < MAX_SECONDS:
        try:
            call_indicator(mid, 1)
        except Exception:
            pass
        time.sleep(INTERVAL)
    try:
        os.unlink(pid_path(mid))
    except OSError:
        pass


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
            _tmp = _sp + ".tmp"
            _fd = os.open(_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(_fd, "w", encoding="utf-8") as _f:
                json.dump(_st, _f)
            os.replace(_tmp, _sp)
        except Exception:
            pass
        # Stop any previous loops first: only one typing indicator at a
        # time, so an old task can never leave "typing" showing.
        try:
            for name in os.listdir(STATE):
                if name.startswith("typing-") and name.endswith(".pid"):
                    stop(name[len("typing-"):-len(".pid")], quiet=True)
        except OSError:
            pass
        stop(mid, quiet=True)
        proc = subprocess.Popen(
            ["python3", os.path.abspath(__file__), mid, "loop"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        fd = os.open(pid_path(mid), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(str(proc.pid))
        os.chmod(pid_path(mid), 0o600)
        print("TYPING-KEEPALIVE-ON")
    elif cmd == "stop":
        try:
            for name in os.listdir(STATE):
                if name.startswith("typing-") and name.endswith(".pid"):
                    stop(name[len("typing-"):-len(".pid")], quiet=True)
        except OSError:
            pass
        stop(mid)
        try:
            call_indicator(mid, 2)
        except Exception:
            pass
        print("TYPING-KEEPALIVE-OFF")
    else:
        print("FAIL unknown-command")
        sys.exit(1)


def stop(mid, quiet=False):
    try:
        with open(pid_path(mid)) as f:
            pid = int(f.read().strip())
    except Exception:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        os.unlink(pid_path(mid))
    except OSError:
        pass


if __name__ == "__main__":
    main()
