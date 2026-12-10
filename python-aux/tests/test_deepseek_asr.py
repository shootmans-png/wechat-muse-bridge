#!/usr/bin/env python3
"""Offline tests for standby DeepSeek ASR. Mock HTTP only, no live call."""
import importlib.util
import json
import os
import subprocess
import threading
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer

BASE = os.path.expanduser("~/workspace/wechat-bridge")
spec = importlib.util.spec_from_file_location(
    "deepseek_asr", os.path.join(BASE, "deepseek_asr.py"))
asr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(asr)

# not configured: no network, exact error (env cleared, config disabled)
env = {k: v for k, v in os.environ.items()
       if not k.startswith("DEEPSEEK_")}
env["DEEPSEEK_ASR_CONFIG"] = "/nonexistent/deepseek_asr.json"
r = subprocess.run(["python3", os.path.join(BASE, "deepseek_asr.py"), "123"],
                   capture_output=True, text=True, env=env, timeout=30)
assert json.loads(r.stdout) == {"error": "asr_not_configured"}, r.stdout

# endpoint allowlist
assert asr.endpoint_ok("https://api.deepseek.com/v1/tools/asr")
assert asr.endpoint_ok("http://127.0.0.1:9/asr")
assert not asr.endpoint_ok("https://example.com/asr")
assert not asr.endpoint_ok("http://api.deepseek.com/v1/tools/asr")

# existing sample WAV format check (24kHz mono 16-bit is acceptable PCM;
# production path resamples to 16kHz before upload)
sample = os.path.join(BASE, "media", "7535916290947936392.wav")
if os.path.exists(sample):
    dur = asr.check_wav(sample)
    assert 0 < dur <= 120
    with wave.open(sample, "rb") as w:
        assert w.getsampwidth() == 2 and w.getnchannels() == 1

# mock server: request shape + response parsing
seen = {}


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers["Content-Length"])
        seen["body"] = self.rfile.read(n)
        seen["auth"] = self.headers.get("Authorization")
        seen["ctype"] = self.headers.get("Content-Type")
        seen["path"] = self.path
        out = json.dumps({"text": "你好露娜", "duration_ms": 1220}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), H)
t = threading.Thread(target=srv.serve_forever, daemon=True)
t.start()
try:
    wav = open(sample, "rb").read() if os.path.exists(sample) else b"RIFFtest"
    out = asr.post_asr(f"http://127.0.0.1:{srv.server_port}/v1/tools/asr",
                       "test-key-not-real", wav, timeout=10)
finally:
    srv.shutdown()
assert out == {"text": "你好露娜", "duration_ms": 1220}
assert seen["auth"] == "Bearer test-key-not-real"
assert seen["path"] == "/v1/tools/asr"
assert seen["ctype"].startswith("multipart/form-data; boundary=")
assert b'name="file"' in seen["body"] and b"voice.wav" in seen["body"]
assert wav in seen["body"]
print("ALL PASS")
