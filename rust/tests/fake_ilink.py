#!/usr/bin/env python3
"""Fake iLink server for offline daemon end-to-end testing.

Listens on 127.0.0.1:8765 and mimics the endpoints the Rust bridge
uses. No real WeChat account, no real token, no external network.
- getUpdates call 1: one text message (msg A).
- getUpdates call 2: the SAME msg A again (dedupe check — the bridge
  must NOT send a second reply), plus msg B from a stranger
  (H1 bound-sender check — the bridge must log it and NOT reply).
- getUpdates call 3+: empty.
- sendMessage: records the body to sends.log, answers message_id 999.
- getConfig: answers a typing_ticket. sendTyping / notify*: {}.
All requests are appended to requests.log.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CALLS = {"getupdates": 0}

MSG_A = {
    "message_id": 12345,
    "from_user_id": "tester@im.wechat",
    "to_user_id": "bot@im.bot",
    "client_id": "client-a",
    "message_type": 1,
    "message_state": 2,
    "context_token": "CTX-TEST",
    "seq": 1,
    "item_list": [{"type": 1, "text_item": {"text": "你好，Rust 测试"}}],
}

# A message from someone who is NOT the bound sender (the session's
# ilink_user_id is tester@im.wechat): the daemon must log it to the
# inbox and never reply, never call the responder for it.
MSG_B = {
    "message_id": 12346,
    "from_user_id": "stranger@im.wechat",
    "to_user_id": "bot@im.bot",
    "client_id": "client-b",
    "message_type": 1,
    "message_state": 2,
    "context_token": "CTX-STRANGER",
    "seq": 2,
    "item_list": [{"type": 1, "text_item": {"text": "陌生人消息"}}],
}


def log(name, obj):
    with open(os.path.join(HERE, name), "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


class H(BaseHTTPRequestHandler):
    def _send_json(self, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            return {"_unparsed": raw.decode("utf-8", "replace")}

    def do_POST(self):
        body = self._body()
        log("requests.log", {"path": self.path, "body": body})
        if self.path.endswith("/ilink/bot/getupdates"):
            CALLS["getupdates"] += 1
            n = CALLS["getupdates"]
            if n == 1:
                self._send_json(
                    {"ret": 0, "get_updates_buf": "BUF-TEST-1", "msgs": [MSG_A]}
                )
            elif n == 2:
                # Same message again: bridge must dedupe, not re-reply.
                # Plus a stranger's message: bridge must log it and
                # NOT reply (bound-sender gate).
                self._send_json(
                    {"ret": 0, "get_updates_buf": "BUF-TEST-1", "msgs": [MSG_A, MSG_B]}
                )
            else:
                self._send_json(
                    {"ret": 0, "get_updates_buf": "BUF-TEST-1", "msgs": []}
                )
        elif self.path.endswith("/ilink/bot/sendmessage"):
            log("sends.log", body)
            self._send_json({"message_id": 999})
        elif self.path.endswith("/ilink/bot/getconfig"):
            self._send_json({"ret": 0, "typing_ticket": "TICKET-TEST"})
        elif self.path.endswith("/ilink/bot/sendtyping"):
            self._send_json({})
        elif self.path.endswith("/ilink/bot/msg/notifystart"):
            self._send_json({})
        elif self.path.endswith("/ilink/bot/msg/notifystop"):
            self._send_json({})
        else:
            self._send_json({"ret": 0})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    for name in ("requests.log", "sends.log"):
        p = os.path.join(HERE, name)
        if os.path.exists(p):
            os.remove(p)
    ThreadingHTTPServer(("127.0.0.1", 8765), H).serve_forever()
