#!/usr/bin/env python3
"""Alibaba Qwen3-ASR-Flash transcription for one WeChat voice message.

Default OFF (the operator approved preparation 2026-12-12; live behavior
unchanged until he provides the key and tests). Normal voice path
still uses WeChat's own transcription; nothing calls this yet.

Usage: python3 qwen_asr.py <message_id>
Prints {"text": ..., "seconds": ..., "source": "qwen3-asr-flash"}
or {"error": <reason>, "fallback": "wechat_text"} so the caller can
always fall back to WeChat transcription.

Config: state/qwen_asr.json (0600)
  {"enabled": true, "workspace_id": "<Bailian Workspace ID>"}
API key lives only in Secure Vault (custom.dashscope), injected as a
surrogate; raw key never in files/argv/logs. Disabled, missing
workspace, or missing credential -> {"error": "asr_not_configured"},
no network, no media download.

API shape verified 2026-12-12 from official docs
https://help.aliyun.com/zh/model-studio/qwen-asr-api-reference
(DashScope sync call, Beijing):
  POST https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1/
       services/aigc/multimodal-generation/generation
  Bearer key; model qwen3-asr-flash; input.messages with an optional
  system message carrying context/entity vocabulary first, then a
  user message {"audio": "data:audio/wav;base64,..."};
  parameters.asr_options. Max 5 minutes, encoded audio <=10MB.
  Response: output.choices[0].message.content[0].text, usage.seconds.
System-context content shape [{"text": ...}] per Alibaba Qwen
platform speech-recognition best-practice doc (same model/messages).
No `language` is sent: the operator mixes Chinese and English names, and
the docs say not to pin a language for mixed audio.
Price (official model page, Beijing): 0.00022 yuan/second.
"""
import base64
import json
import os
import re
import sys
import urllib.request
import wave
from urllib.parse import urlparse

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
from deepseek_asr import ensure_wav16k  # noqa: E402  (download/Silk/16k WAV)

MODEL = "qwen3-asr-flash"
MAX_SECONDS = 300          # official: up to 5 minutes
MAX_ENCODED = 10 * 1024 * 1024  # official: encoded audio <=10MB
TIMEOUT = 30


def fail(reason):
    print(json.dumps({"error": reason, "fallback": "wechat_text"},
                     ensure_ascii=False))
    sys.exit(1)


def config_path():
    return os.environ.get("QWEN_ASR_CONFIG") or \
        os.path.join(BASE, "state", "qwen_asr.json")


def hotwords_path():
    return os.environ.get("QWEN_ASR_HOTWORDS") or \
        os.path.join(BASE, "asr_hotwords.md")


def load_config():
    cfg = {}
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg = json.load(f) or {}
    except Exception:
        cfg = {}
    enabled = cfg.get("enabled") is True or \
        os.environ.get("QWEN_ASR_ENABLED") == "1"
    workspace = (os.environ.get("QWEN_ASR_WORKSPACE_ID")
                 or cfg.get("workspace_id") or "").strip()
    endpoint = os.environ.get("QWEN_ASR_ENDPOINT") or cfg.get("endpoint")
    if not endpoint and re.fullmatch(r"[A-Za-z0-9_-]+", workspace or ""):
        endpoint = (f"https://{workspace}.cn-beijing.maas.aliyuncs.com"
                    "/api/v1/services/aigc/multimodal-generation/generation")
    return enabled, workspace, endpoint


def endpoint_ok(url):
    if not url:
        return False
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if u.scheme == "https" and host.endswith(".cn-beijing.maas.aliyuncs.com"):
        return True
    # Loopback only, for offline mock tests.
    return u.scheme == "http" and host in ("127.0.0.1", "localhost")


def load_hotwords(path=None):
    words = []
    try:
        with open(path or hotwords_path(), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("- ") and line[2:].strip():
                    words.append(line[2:].strip())
    except Exception:
        return []
    return words


def build_payload(wav_bytes, hotwords):
    messages = []
    if hotwords:
        messages.append({"role": "system",
                         "content": [{"text": ", ".join(hotwords)}]})
    data_uri = "data:audio/wav;base64," + \
        base64.b64encode(wav_bytes).decode()
    messages.append({"role": "user", "content": [{"audio": data_uri}]})
    return {"model": MODEL,
            "input": {"messages": messages},
            "parameters": {"result_format": "message",
                           "asr_options": {"enable_itn": False}}}


def post_asr(endpoint, payload, timeout=TIMEOUT):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=body, method="POST",
        headers={"Content-Type": "application/json"})
    host = (urlparse(endpoint).hostname or "").lower()
    if host.endswith(".cn-beijing.maas.aliyuncs.com"):
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, "custom.dashscope",
                                 allowed_hosts=[host])
    # Loopback mock tests send no credential at all.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            raise RuntimeError("redirect refused")
    with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_response(out):
    try:
        content = out["output"]["choices"][0]["message"]["content"]
        text = "".join(c.get("text", "") for c in content
                       if isinstance(c, dict)).strip()
    except Exception:
        return "", None
    return text, (out.get("usage") or {}).get("seconds")


def check_wav(path):
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            fail("wav is not 16-bit mono PCM")
        dur = w.getnframes() / float(w.getframerate())
    if dur > MAX_SECONDS:
        fail("wav exceeds 300s ASR limit")
    if os.path.getsize(path) * 4 // 3 + 64 > MAX_ENCODED:
        fail("encoded wav exceeds 10MB ASR limit")
    return dur


def main():
    if len(sys.argv) < 2:
        fail("usage: qwen_asr.py <message_id>")
    try:
        mid = int(sys.argv[1])
    except ValueError:
        fail("bad message_id")
    enabled, _workspace, endpoint = load_config()
    if not enabled or not endpoint:
        fail("asr_not_configured")
    if not endpoint_ok(endpoint):
        fail("asr endpoint not allowed")
    wav16 = ensure_wav16k(mid)
    check_wav(wav16)
    with open(wav16, "rb") as f:
        wav_bytes = f.read()
    payload = build_payload(wav_bytes, load_hotwords())
    try:
        out = post_asr(endpoint, payload)
    except Exception as e:
        # Missing Secure Vault credential surfaces here too; either
        # way the caller falls back to WeChat transcription.
        fail(f"asr request failed: {type(e).__name__}")
    if out.get("code"):
        fail(f"asr api error: {out.get('code')}")
    text, seconds = parse_response(out)
    if not text:
        fail("asr returned empty text")
    print(json.dumps({"text": text, "seconds": seconds,
                      "source": MODEL}, ensure_ascii=False))


if __name__ == "__main__":
    main()
