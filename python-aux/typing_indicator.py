#!/usr/bin/env python3
"""Typing indicator for one inbound message_id (best-effort).

Usage: typing_indicator.py <message_id> <1|2|on|off> [--dry-run]
  status 1 / on  = working (sendTyping status 1)
  status 2 / off = done    (sendTyping status 2)
Prints only TYPING-ON, TYPING-OFF, or FAIL <short reason>.
Never prints bot_token, context_token, or typing_ticket; no secret is
ever passed on argv (argv carries only message_id + status).

Flow mirrors the Rust daemon path (wechat-bridge-rs get_typing_ticket /
send_typing, weixin-agent protocol): POST /ilink/bot/getconfig with
{ilink_user_id, context_token, base_info} to get a typing_ticket, then
POST /ilink/bot/sendtyping with {ilink_user_id, status, typing_ticket,
base_info}. Bound-sender gate (H1) same as responder_send.py /
send_media.py: the inbound sender must be session.json ilink_user_id,
and the indicator is only ever sent to that bound user. This script
does NOT mark replied.jsonl and sends no message text.

--dry-run: offline request-construction check. Validates the bound
sender and prints the two request shapes with every secret redacted;
makes no network call. Live behaviour is unverified until the operator sees
the indicator in WeChat; a FAIL here must never block the real reply.
"""
import base64
import json
import os
import secrets
import sys
import time
import urllib.request

BASE = os.path.expanduser("~/workspace/wechat-bridge")
BASE_INFO = {"channel_version": "3.0.1/muse-weixin-bridge-rs-0.1.0",
             "bot_agent": "Muse-Weixin-Bridge-RS/0.1.0"}
STATUS = {"1": 1, "on": 1, "working": 1, "2": 2, "off": 2, "done": 2}


def build_getconfig_body(user_id, context_token):
    body = {"ilink_user_id": user_id, "base_info": BASE_INFO}
    if context_token:
        body["context_token"] = context_token
    return body


def build_sendtyping_body(user_id, ticket, status):
    body = {"ilink_user_id": user_id, "status": status,
            "base_info": BASE_INFO}
    if ticket:
        body["typing_ticket"] = ticket
    return body


def redact_body(body):
    out = {}
    for k, v in body.items():
        if k in ("context_token", "typing_ticket"):
            out[k] = "<redacted>"
        elif k == "ilink_user_id":
            out[k] = "<bound-user>"
        else:
            out[k] = v
    return out


def api_post(baseurl, token, uin_b64, endpoint, body):
    req = urllib.request.Request(
        baseurl.rstrip("/") + endpoint,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "AuthorizationType": "ilink_bot_token",
                 "Authorization": f"Bearer {token}",
                 "X-WECHAT-UIN": uin_b64,
                 "iLink-App-Id": "bot",
                 "iLink-App-ClientVersion": "196609",
                 "User-Agent": BASE_INFO["bot_agent"]},
        method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else {}


def fail(reason):
    print(f"FAIL {reason}")
    sys.exit(1)


def main(argv):
    dry = "--dry-run" in argv
    args = [a for a in argv if a != "--dry-run"]
    if len(args) != 2:
        fail("usage: typing_indicator.py <message_id> <1|2|on|off>")
    try:
        mid = int(args[0])
    except ValueError:
        fail("bad-message-id")
    status = STATUS.get(args[1].lower())
    if status is None:
        fail("bad-status")

    try:
        session = json.load(open(f"{BASE}/state/session.json",
                                 encoding="utf-8"))
    except Exception:
        fail("no-session")
    bound = session.get("ilink_user_id")
    token = session.get("bot_token")
    if not bound or not token:
        fail("no-bound-sender")
    baseurl = session.get("baseurl") or "https://ilinkai.weixin.qq.com"
    uin_b64 = session.get("x_wechat_uin_b64") or base64.b64encode(
        str(secrets.randbelow(2**32)).encode()).decode()

    rec = None
    try:
        with open(f"{BASE}/inbox.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if (r.get("message") or {}).get("message_id") == mid:
                    rec = r
                    break
    except FileNotFoundError:
        pass
    if rec is None:
        fail("not-found")
    msg = rec["message"]
    if msg.get("from_user_id") != bound:
        fail("wrong-sender")
    context_token = msg.get("context_token", "")

    getconfig_body = build_getconfig_body(bound, context_token)
    if dry:
        print(json.dumps({
            "dry_run": True,
            "getconfig": {"endpoint": "/ilink/bot/getconfig",
                          "body": redact_body(getconfig_body)},
            "sendtyping": {
                "endpoint": "/ilink/bot/sendtyping",
                "body": redact_body(build_sendtyping_body(
                    bound, "<from-getconfig>", status))},
        }, ensure_ascii=False))
        return

    ticket = None
    cache_path = f"{BASE}/state/typing-ticket.json"
    try:
        c = json.load(open(cache_path, encoding="utf-8"))
        if time.time() - c.get("ts", 0) < 600:
            ticket = c.get("ticket")
    except Exception:
        pass
    if not ticket:
        try:
            resp = api_post(baseurl, token, uin_b64,
                            "/ilink/bot/getconfig", getconfig_body)
            ticket = resp.get("typing_ticket")
            if ticket:
                fd = os.open(cache_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"ticket": ticket, "ts": time.time()}, f)
        except Exception:
            ticket = None  # best-effort, same as the Rust daemon path
    try:
        resp = api_post(baseurl, token, uin_b64,
                        "/ilink/bot/sendtyping",
                        build_sendtyping_body(bound, ticket, status))
    except Exception as e:
        fail(f"sendtyping-{type(e).__name__}")
    if isinstance(resp, dict) and resp.get("ret") not in (None, 0):
        fail(f"sendtyping-ret-{resp.get('ret')}")
    print("TYPING-ON" if status == 1 else "TYPING-OFF")


if __name__ == "__main__":
    main(sys.argv[1:])
