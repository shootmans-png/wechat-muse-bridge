#!/usr/bin/env python3
"""Offline tests for Qwen3-ASR helper. Mock HTTP only, no Alibaba call,
no real key, no live bridge contact."""
import base64
import importlib.util
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

BASE = os.path.expanduser("~/workspace/wechat-bridge")
spec = importlib.util.spec_from_file_location(
    "qwen_asr", os.path.join(BASE, "qwen_asr.py"))
asr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(asr)

# default OFF: no config -> exact not-configured error + fallback, no network
env = {k: v for k, v in os.environ.items() if not k.startswith("QWEN_")}
env["QWEN_ASR_CONFIG"] = "/nonexistent/qwen_asr.json"
r = subprocess.run(["python3", os.path.join(BASE, "qwen_asr.py"), "123"],
                   capture_output=True, text=True, env=env, timeout=30)
assert r.returncode == 1
assert json.loads(r.stdout) == {"error": "asr_not_configured",
                                "fallback": "wechat_text"}, r.stdout

# enabled but no workspace/endpoint -> still not configured
env["QWEN_ASR_ENABLED"] = "1"
r = subprocess.run(["python3", os.path.join(BASE, "qwen_asr.py"), "123"],
                   capture_output=True, text=True, env=env, timeout=30)
assert json.loads(r.stdout)["error"] == "asr_not_configured", r.stdout

# endpoint allowlist: Beijing MaaS only, plus loopback mocks
assert asr.endpoint_ok(
    "https://ws1.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/"
    "multimodal-generation/generation")
assert asr.endpoint_ok("http://127.0.0.1:9/asr")
assert not asr.endpoint_ok("https://example.com/asr")
assert not asr.endpoint_ok("https://dashscope.aliyuncs.com/api/v1")
assert not asr.endpoint_ok("http://ws1.cn-beijing.maas.aliyuncs.com/x")
assert not asr.endpoint_ok(None)

# workspace id builds the official Beijing endpoint; junk id does not
os.environ["QWEN_ASR_CONFIG"] = "/nonexistent/qwen_asr.json"
os.environ["QWEN_ASR_WORKSPACE_ID"] = "llm-abc123"
os.environ.pop("QWEN_ASR_ENDPOINT", None)
_, _, ep = asr.load_config()
assert ep == ("https://llm-abc123.cn-beijing.maas.aliyuncs.com/api/v1/"
               "services/aigc/multimodal-generation/generation"), ep
os.environ["QWEN_ASR_WORKSPACE_ID"] = "evil.com/x"
_, _, ep = asr.load_config()
assert ep is None, ep
os.environ.pop("QWEN_ASR_WORKSPACE_ID", None)

# hotwords: a terms file loads, missing file is empty not fatal
import tempfile
with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
    fh.write("Orca\n主会话\n"); _hw = fh.name
words = asr.load_hotwords(_hw)
for w in ("Orca", "主会话"):
    assert w in words, w
assert asr.load_hotwords("/nonexistent/hotwords.md") == []

# payload shape: system vocabulary first, base64 WAV, no pinned language
p = asr.build_payload(b"RIFFfakewav", ["Orca", "主会话"])
assert p["model"] == "qwen3-asr-flash"
msgs = p["input"]["messages"]
assert msgs[0] == {"role": "system",
                   "content": [{"text": "Orca, 主会话"}]}
uri = msgs[1]["content"][0]["audio"]
assert uri.startswith("data:audio/wav;base64,")
assert base64.b64decode(uri.split(",", 1)[1]) == b"RIFFfakewav"
assert "language" not in p["parameters"]["asr_options"]
assert len(asr.build_payload(b"x", [])["input"]["messages"]) == 1

# response parsing: official shape, empty, malformed
ok = {"output": {"choices": [{"finish_reason": "stop", "message": {
    "role": "assistant", "content": [{"text": "查一下主会话里的 Orca。"}],
    "annotations": [{"language": "zh", "type": "audio_info",
                     "emotion": "neutral"}]}}]},
    "usage": {"seconds": 4}, "request_id": "test"}
assert asr.parse_response(ok) == ("查一下主会话里的 Orca。", 4)
assert asr.parse_response({}) == ("", None)
assert asr.parse_response({"output": {"choices": []}}) == ("", None)

# mock server: request shape, no credential on loopback, response round-trip
seen = {}


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers["Content-Length"])
        seen["body"] = json.loads(self.rfile.read(n))
        seen["auth"] = self.headers.get("Authorization")
        seen["path"] = self.path
        out = json.dumps(ok).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    out = asr.post_asr(
        f"http://127.0.0.1:{srv.server_port}/api/v1/services/aigc/"
        "multimodal-generation/generation", p, timeout=10)
finally:
    srv.shutdown()
assert asr.parse_response(out)[0] == "查一下主会话里的 Orca。"
assert seen["auth"] is None  # no key ever sent to a mock
assert seen["body"]["model"] == "qwen3-asr-flash"
assert seen["body"]["input"]["messages"][0]["role"] == "system"
print("ALL PASS")
