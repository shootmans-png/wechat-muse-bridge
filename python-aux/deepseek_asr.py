#!/usr/bin/env python3
"""Standby DeepSeek ASR fallback for one WeChat voice message.

Default OFF. Normal voice path uses WeChat's own transcription and
never calls this. Responder may call it only when wechat_text is
empty/missing or the operator explicitly asks to re-transcribe (重转).

Usage: python3 deepseek_asr.py <message_id>
Prints {"text": ..., "duration_ms": ...} or {"error": <reason>}.

Config: state/deepseek_asr.json (0600) {"enabled": true} plus
DeepSeek credential in Secure Vault (custom.deepseek), injected as
surrogate; raw key never in files/argv/logs. Disabled ->
{"error": "asr_not_configured"}, no network, no media download.

Interface (secondary sources citing official docs, 2026-12-08;
not live-verified, no key yet): POST
https://api.deepseek.com/v1/tools/asr, multipart file field,
Bearer key, 16-bit PCM WAV or Ogg Opus, <=8MiB, <=120s, returns
text/duration_ms. Reported price is not treated as verified here.
"""
import json
import os
import subprocess
import sys
import urllib.request
import uuid
import wave
from urllib.parse import urlparse

BASE = os.path.expanduser("~/workspace/wechat-bridge")
CONFIG = os.environ.get("DEEPSEEK_ASR_CONFIG") or os.path.join(BASE, "state", "deepseek_asr.json")
DEFAULT_ENDPOINT = "https://api.deepseek.com/v1/tools/asr"
MAX_BYTES = 8 * 1024 * 1024
MAX_SECONDS = 120


def fail(reason):
    print(json.dumps({"error": reason}, ensure_ascii=False))
    sys.exit(1)


def load_config():
    cfg = {}
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except Exception:
        cfg = {}
    key = "vault" if cfg.get("enabled") is True else ""
    enabled = cfg.get("enabled") is True or \
        os.environ.get("DEEPSEEK_ASR_ENABLED") == "1"
    endpoint = os.environ.get("DEEPSEEK_ASR_ENDPOINT") or \
        cfg.get("endpoint") or DEFAULT_ENDPOINT
    return enabled, key.strip(), endpoint


def endpoint_ok(url):
    u = urlparse(url)
    if u.scheme == "https" and u.hostname == "api.deepseek.com":
        return True
    # Loopback only, for offline mock tests.
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")


def build_multipart(wav_bytes, filename="voice.wav"):
    boundary = "----wechat-bridge-" + uuid.uuid4().hex
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    return head + wav_bytes + tail, f"multipart/form-data; boundary={boundary}"


def post_asr(endpoint, key, wav_bytes, timeout=60):
    body, ctype = build_multipart(wav_bytes)
    req = urllib.request.Request(
        endpoint, data=body, method="POST",
        headers={"Content-Type": ctype})
    host = urlparse(endpoint).hostname
    if host == "api.deepseek.com":
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, "custom.deepseek",
                                 allowed_hosts=["api.deepseek.com"])
    else:  # loopback mock tests only
        req.add_header("Authorization", f"Bearer {key}")
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            raise RuntimeError("redirect refused")
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_wav(path):
    if os.path.getsize(path) > MAX_BYTES:
        fail("wav exceeds 8MiB ASR limit")
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            fail("wav is not 16-bit mono PCM")
        dur = w.getnframes() / float(w.getframerate())
    if dur > MAX_SECONDS:
        fail("wav exceeds 120s ASR limit")
    return dur


def ensure_wav16k(mid):
    """Download/decrypt voice, Silk-decode, resample to 16kHz mono WAV."""
    r = subprocess.run(
        ["python3", os.path.join(BASE, "media_download.py"), str(mid)],
        capture_output=True, text=True, timeout=90)
    try:
        dl = json.loads(r.stdout.strip())
    except Exception:
        fail("voice download failed")
    if dl.get("error") or dl.get("media_kind") != "voice":
        fail(f"voice download failed: {dl.get('error', 'not voice')}")
    silk = dl["path"]
    wav24 = os.path.join(BASE, "media", f"{mid}-asr24.wav")
    wav16 = os.path.join(BASE, "media", f"{mid}-asr16.wav")
    for p in (wav24, wav16):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        os.chmod(p, 0o600)
    r = subprocess.run(
        ["node", os.path.join(BASE, "tools", "silk_to_wav.js"), silk, wav24],
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        fail("silk decode failed")
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", wav24,
         "-ac", "1", "-ar", "16000", "-sample_fmt", "s16", wav16],
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        fail("wav resample failed")
    os.chmod(wav16, 0o600)
    return wav16


def main():
    if len(sys.argv) < 2:
        fail("usage: deepseek_asr.py <message_id>")
    try:
        mid = int(sys.argv[1])
    except ValueError:
        fail("bad message_id")
    enabled, key, endpoint = load_config()
    if not enabled or not key:
        fail("asr_not_configured")
    if not endpoint_ok(endpoint):
        fail("asr endpoint not allowed")
    wav16 = ensure_wav16k(mid)
    check_wav(wav16)
    with open(wav16, "rb") as f:
        wav_bytes = f.read()
    try:
        out = post_asr(endpoint, key, wav_bytes)
    except Exception as e:
        fail(f"asr request failed: {type(e).__name__}")
    text = (out.get("text") or "").strip()
    if not text:
        fail("asr returned empty text")
    print(json.dumps({"text": text,
                      "duration_ms": out.get("duration_ms")},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
