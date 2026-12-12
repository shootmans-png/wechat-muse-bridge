#!/usr/bin/env python3
"""Responder singleton lease + fencing token (framework tuning P0-4,
Bruce confirmed 2026-12-12).

Problem: heartbeat proves a script runs, not that the agent is alive;
an over-eager respawn can create TWO responders answering Bruce.

  responder_lease.py acquire [--owner <label>] [--force]
      Claim the lease. If a fresh lease (heartbeat within TTL,
      default 900 s, WECHAT_LEASE_TTL_SECS) is held by another
      token: exit 3, print holder info (never its token) -- the
      would-be second responder must stand down. --force is only
      for a verified-dead holder (respawn path after busy precheck);
      it mints a NEW token, fencing the old holder out.
      Success prints the token ONCE to the acquirer: export it as
      WECHAT_RESPONDER_TOKEN for watcher/senders in that session.
  responder_lease.py renew    # token from WECHAT_RESPONDER_TOKEN
  responder_lease.py release  # token from WECHAT_RESPONDER_TOKEN
  responder_lease.py status   # holder/age, token shown as suffix only
  responder_lease.py check    # exit 0 iff env token is current holder
                              # (or no lease exists); 3 if fenced out

Renewal (heartbeat P1, 2026-12-12): ONLY the responder agent itself
renews, via responder_heartbeat.beat presenting the holder token
(each turn / bounded-watcher wake / dispatch / result collection /
send). The watcher poll and the detached keepalive NEVER renew --
they only check fencing. An expired lease + stale agent beat + no
progressing task means the responder is truly gone (assess()).
Fencing points: responder_check checks (no renew) + refuses to
deliver a message to a fenced-out watcher ({"lease_lost": true});
bridge_common.check_lease_fence() refuses a send presenting a stale
token. Phased enforcement: a sender presenting NO token is allowed
(legacy responder / main session) until the responder restarts with
the new duties and acquires a lease -- then its token is mandatory
in practice because every path it runs carries the env var.

State: state/responder.lease.json (atomic, 0600, flock-guarded).
Env: WECHAT_RESPONDER_LEASE overrides the path (tests).
"""
import argparse
import fcntl
import json
import os
import secrets
import sys
import time

BASE = os.path.expanduser("~/workspace/wechat-bridge")
LEASE_PATH = (os.environ.get("WECHAT_RESPONDER_LEASE")
              or os.path.join(BASE, "state", "responder.lease.json"))
TTL_SECS = int(os.environ.get("WECHAT_LEASE_TTL_SECS") or 900)
sys.path.insert(0, BASE)
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None


def _load():
    try:
        with open(LEASE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("token"):
            return data
    except Exception:
        pass
    return None


def _save(data):
    os.makedirs(os.path.dirname(LEASE_PATH), exist_ok=True)
    tmp = "%s.tmp.%d" % (LEASE_PATH, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, LEASE_PATH)
    os.chmod(LEASE_PATH, 0o600)


class _Lock:
    def __enter__(self):
        os.makedirs(os.path.dirname(LEASE_PATH), exist_ok=True)
        self.fd = os.open(LEASE_PATH + ".lock",
                          os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
        return False


def _fresh(rec, now=None):
    if not rec:
        return False
    now = time.time() if now is None else now
    try:
        return now - float(rec.get("heartbeat_at") or 0) < TTL_SECS
    except (TypeError, ValueError):
        return False


def acquire(owner="responder", force=False, now=None):
    now = time.time() if now is None else now
    with _Lock():
        cur = _load()
        if cur and _fresh(cur, now) and not force:
            _log("responder_lease", "acquire_refused",
                 {"stage": "lease", "actor": owner})
            return 3, {"ok": False, "error": "lease_held",
                       "owner": cur.get("owner"),
                       "age_secs": int(now - float(
                           cur.get("heartbeat_at") or now)),
                       "ttl_secs": TTL_SECS,
                       "hint": "another responder is live; stand down "
                               "(--force only if verified dead)"}
        rec = {"token": secrets.token_hex(16), "owner": owner,
               "session_id": "resp-" + secrets.token_hex(4),
               "acquired_at": int(now), "heartbeat_at": int(now),
               "generation": int((cur or {}).get("generation") or 0) + 1,
               "forced": bool(force and cur)}
        _save(rec)
    _log("responder_lease", "acquired",
         {"stage": "lease", "actor": owner,
          "attempt": rec["generation"]})
    return 0, {"ok": True, "token": rec["token"], "owner": owner,
               "session_id": rec["session_id"],
               "generation": rec["generation"], "ttl_secs": TTL_SECS,
               "export": "WECHAT_RESPONDER_SESSION_ID=" + rec["session_id"] + " WECHAT_RESPONDER_TOKEN=<token>"}


def renew(token=None, now=None):
    token = token or os.environ.get("WECHAT_RESPONDER_TOKEN")
    now = time.time() if now is None else now
    if not token:
        return 1, {"ok": False, "error": "no_token"}
    with _Lock():
        cur = _load()
        if not cur or cur.get("token") != token:
            return 3, {"ok": False, "error": "lease_lost"}
        cur["heartbeat_at"] = int(now)
        _save(cur)
    return 0, {"ok": True, "generation": cur.get("generation")}


def release(token=None):
    token = token or os.environ.get("WECHAT_RESPONDER_TOKEN")
    if not token:
        return 1, {"ok": False, "error": "no_token"}
    with _Lock():
        cur = _load()
        if not cur or cur.get("token") != token:
            return 3, {"ok": False, "error": "lease_lost"}
        try:
            os.unlink(LEASE_PATH)
        except OSError:
            pass
    _log("responder_lease", "released", {"stage": "lease",
                                         "actor": cur.get("owner")})
    return 0, {"ok": True, "released": True}


def check(token=None):
    """Fencing verdict for a presenting token. No token / no lease =
    allowed (phased enforcement, see docstring)."""
    token = token if token is not None else os.environ.get(
        "WECHAT_RESPONDER_TOKEN")
    cur = _load()
    if not token or not cur:
        return 0, {"ok": True, "fenced": False,
                   "reason": "no_token" if not token else "no_lease"}
    if cur.get("token") == token:
        return 0, {"ok": True, "fenced": False, "reason": "holder"}
    if not _fresh(cur):
        return 0, {"ok": True, "fenced": False, "reason": "lease_stale"}
    return 3, {"ok": False, "fenced": True, "error": "lease_lost",
               "owner": cur.get("owner"),
               "generation": cur.get("generation")}


def status(now=None):
    now = time.time() if now is None else now
    cur = _load()
    if not cur:
        return {"ok": True, "held": False}
    return {"ok": True, "held": True, "owner": cur.get("owner"),
            "session_id": cur.get("session_id"),
            "expired": not _fresh(cur, now),
            "generation": cur.get("generation"),
            "age_secs": int(now - float(cur.get("heartbeat_at") or now)),
            "fresh": _fresh(cur, now), "ttl_secs": TTL_SECS,
            "token_suffix": str(cur.get("token"))[-4:]}


def main(argv=None):
    p = argparse.ArgumentParser(description="Responder singleton lease.")
    sub = p.add_subparsers(dest="cmd")
    ap = sub.add_parser("acquire")
    ap.add_argument("--owner", default="responder")
    ap.add_argument("--force", action="store_true")
    for name in ("renew", "release", "check", "status"):
        sub.add_parser(name)
    a = p.parse_args(argv)
    if a.cmd == "acquire":
        rc, payload = acquire(owner=a.owner, force=a.force)
    elif a.cmd == "renew":
        rc, payload = renew()
    elif a.cmd == "release":
        rc, payload = release()
    elif a.cmd == "check":
        rc, payload = check()
    elif a.cmd == "status":
        rc, payload = 0, status()
    else:
        p.print_usage(sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
