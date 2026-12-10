#!/usr/bin/env python3
"""Standby DeepSeek Search/Fetch backup channel.

Default OFF in behaviour: responder calls this only when the operator
explicitly asks, or Luna's own search is not good enough for the
task (the operator, 2026-12-08). Same DeepSeek credential as ASR standby
(Secure Vault custom.deepseek surrogate; raw key never in
files/argv/logs).

Usage:
  python3 deepseek_search.py search <query> [count]
  python3 deepseek_search.py fetch <url>
Prints JSON results or {"error": <reason>}.

Endpoints (official DeepSeek API docs, checked 2026-12-08):
POST https://api.deepseek.com/v1/tools/search {query,count,need_content}
POST https://api.deepseek.com/v1/tools/fetch {url}
Billed per successful request; do not call casually.
"""
import json
import os
import sys
import urllib.request

BASE = os.path.expanduser("~/workspace/wechat-bridge")
CONFIG = os.path.join(BASE, "state", "deepseek_asr.json")


def fail(reason):
    print(json.dumps({"error": reason}, ensure_ascii=False))
    sys.exit(1)


def enabled():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return (json.load(f) or {}).get("enabled") is True
    except Exception:
        return False


def post(path, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com" + path, data=body, method="POST",
        headers={"Content-Type": "application/json"})
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import add_surrogate_to_request
    add_surrogate_to_request(req, "custom.deepseek",
                             allowed_hosts=["api.deepseek.com"])

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            raise RuntimeError("redirect refused")
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    if len(sys.argv) < 3:
        fail("usage: deepseek_search.py search <query> [count] | fetch <url>")
    if not enabled():
        fail("deepseek_not_configured")
    cmd, arg = sys.argv[1], sys.argv[2]
    try:
        if cmd == "search":
            count = int(sys.argv[3]) if len(sys.argv) > 3 else 5
            count = max(1, min(50, count))
            out = post("/v1/tools/search",
                       {"query": arg[:128], "count": count,
                        "need_content": False})
            results = [{k: r.get(k) for k in
                        ("title", "url", "snippet", "summary",
                         "site_name", "date", "authority")}
                       for r in out.get("results", [])]
            print(json.dumps({"results": results}, ensure_ascii=False))
        elif cmd == "fetch":
            out = post("/v1/tools/fetch", {"url": arg})
            print(json.dumps({"title": out.get("title", ""),
                              "content": (out.get("content") or "")[:20000]},
                             ensure_ascii=False))
        else:
            fail("unknown command")
    except SystemExit:
        raise
    except Exception as e:
        fail(f"deepseek request failed: {type(e).__name__}")


if __name__ == "__main__":
    main()
