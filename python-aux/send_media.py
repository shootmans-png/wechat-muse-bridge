#!/usr/bin/env python3
"""Send one media file (image/file/video) as a reply to a message_id.

Usage: send_media.py <message_id> <path> [image|file|video] [caption]
Prints only SENT or FAIL <short reason>. Never prints any token/key.
Outbound voice removed 2026-12-08: official client never sends voice,
server acceptance was not delivery (Bruce confirmed not received).
"""
import base64
import gzip
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)
try:
    from run_log import log_event_safe as _log
except Exception:
    def _log(*a, **k):
        return None
_T0 = time.time()
_LOG_CTX = {"message_id": None, "kind": None}
TOOLS = os.path.join(BASE, "tools")
CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"
MAX_BYTES = 20000000
# Empirically verified 2026-12-08: iLink CDN upload succeeds at
# 827 KB and fails with HTTP 500 at 924 KB. Keep single uploads
# below that boundary and split larger files into parts.
SINGLE_UPLOAD_LIMIT = 800000
PART_SIZE = 700000
MEDIA_TYPE = {"image": 1, "video": 2, "file": 3}
BASE_INFO = {"channel_version": "3.0.1/muse-weixin-bridge-rs-0.1.0",
             "bot_agent": "Muse-Weixin-Bridge-RS/0.1.0"}


def fail(reason):
    # IDs/kind/reason only -- never filename, caption, or tokens.
    _log("media_send", "fail",
         {"message_id": _LOG_CTX["message_id"], "stage": "send",
          "actor": "responder", "kind": _LOG_CTX["kind"],
          "reason": str(reason)[:80],
          "duration_ms": int((time.time() - _T0) * 1000)})
    print(f"FAIL {reason}")
    sys.exit(1)


def padded_size(n):
    return (n // 16 + 1) * 16


def detect_kind(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
        return "image"
    if ext in (".mp4", ".mov", ".webm", ".avi", ".mkv"):
        return "video"
    return "file"


def build_item(kind, download_param, aes_hex, plain_size, cipher_size,
               file_name):
    media = {"encrypt_query_param": download_param,
             "aes_key": base64.b64encode(aes_hex.encode()).decode(),
             "encrypt_type": 1}
    if kind == "image":
        return {"type": 2, "image_item": {"media": media,
                                          "mid_size": cipher_size}}
    if kind == "video":
        return {"type": 5, "video_item": {"media": media,
                                          "video_size": cipher_size}}
    return {"type": 4, "file_item": {"media": media,
                                     "file_name": file_name,
                                     "len": str(plain_size)}}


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
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else {}


def main():
    if len(sys.argv) < 3:
        fail("usage: send_media.py <message_id> <path> [kind] [caption]")
    try:
        mid = int(sys.argv[1])
    except ValueError:
        fail("bad-message-id")
    _LOG_CTX["message_id"] = mid
    path = os.path.expanduser(sys.argv[2])
    kind = sys.argv[3] if len(sys.argv) > 3 else detect_kind(path)
    _LOG_CTX["kind"] = kind
    caption = sys.argv[4] if len(sys.argv) > 4 else ""
    if kind not in MEDIA_TYPE:
        fail("bad-kind")
    if not os.path.isfile(path):
        fail("file-not-found")
    if os.path.getsize(path) > MAX_BYTES:
        fail("file-exceeds-20MB")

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
    with open(f"{BASE}/inbox.jsonl", encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                continue
            if (r.get("message") or {}).get("message_id") == mid:
                rec = r
                break
    if rec is None:
        fail("not-found")
    msg = rec["message"]
    if msg.get("from_user_id") != bound:
        fail("wrong-sender")
    context_token = msg.get("context_token", "")

    if kind == "file" and os.path.getsize(path) > SINGLE_UPLOAD_LIMIT:
        # WeChat clients do not merge split parts, so never send parts.
        # Compress to one file; if it is still too large, fail clearly
        # instead of sending unusable fragments.
        data = open(path, "rb").read()
        compressed = gzip.compress(data, compresslevel=9, mtime=0)
        if len(compressed) > SINGLE_UPLOAD_LIMIT:
            fail("file-too-large-after-compression")
        with tempfile.TemporaryDirectory() as split_dir:
            compressed_path = os.path.join(
                split_dir, os.path.basename(path) + ".gz")
            with open(compressed_path, "wb") as f:
                f.write(compressed)
            result = subprocess.run(
                [sys.executable, os.path.abspath(__file__), str(mid),
                 compressed_path, "file", caption],
                capture_output=True, text=True, timeout=180)
            if result.returncode != 0 or "SENT" not in result.stdout:
                fail("compressed-send-failed")
        _log("media_send", "ok",
             {"message_id": mid, "stage": "sent", "actor": "responder",
              "kind": kind,
              "duration_ms": int((time.time() - _T0) * 1000)})
        print("SENT")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        send_path = path
        plain = open(send_path, "rb").read()
        if len(plain) > MAX_BYTES:
            fail("file-exceeds-20MB")
        sha = hashlib.sha256(plain).hexdigest()
        progress_path = f"{BASE}/state/send_media_progress.json"
        try:
            progress = json.load(open(progress_path, encoding="utf-8"))
        except Exception:
            progress = {}
        pkey = f"{mid}:{kind}:{sha}"
        if progress.get(pkey):
            _log("media_send", "duplicate",
                 {"message_id": mid, "stage": "send",
                  "actor": "responder", "kind": kind})
            print("SENT")
            return

        aes_hex = secrets.token_hex(16)
        filekey = secrets.token_hex(16)
        cipher_size = padded_size(len(plain))
        try:
            up = api_post(baseurl, token, uin_b64,
                          "/ilink/bot/getuploadurl", {
                              "filekey": filekey,
                              "media_type": MEDIA_TYPE[kind],
                              "to_user_id": bound,
                              "rawsize": len(plain),
                              "rawfilemd5": hashlib.md5(plain).hexdigest(),
                              "filesize": cipher_size,
                              "no_need_thumb": True,
                              "aeskey": aes_hex,
                              "base_info": BASE_INFO})
        except Exception as e:
            fail(f"getuploadurl-{type(e).__name__}")
        upload_url = (up.get("upload_full_url") or "").strip()
        if not upload_url and up.get("upload_param"):
            upload_url = (f"{CDN_BASE}/upload?encrypted_query_param="
                          f"{urllib.parse.quote(up['upload_param'])}"
                          f"&filekey={urllib.parse.quote(filekey)}")
        if not upload_url:
            fail("getuploadurl-no-url")

        enc_path = os.path.join(tmpdir, "media.enc")
        r = subprocess.run(
            ["node", os.path.join(TOOLS, "aes_ecb_encrypt.js"),
             send_path, enc_path],
            input=aes_hex.encode(), capture_output=True, timeout=60)
        if r.returncode != 0 or os.path.getsize(enc_path) != cipher_size:
            fail("encrypt-failed")
        cipher = open(enc_path, "rb").read()

        download_param = None
        last = "cdn-upload-failed"
        for _ in range(3):
            req = urllib.request.Request(
                upload_url, data=cipher,
                headers={"Content-Type": "application/octet-stream"},
                method="POST")
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    status = resp.status
                    download_param = resp.headers.get("x-encrypted-param")
                    resp.read()
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500:
                    fail(f"cdn-upload-http-{e.code}")
                last = f"cdn-upload-http-{e.code}"
                continue
            except Exception as e:
                last = f"cdn-upload-{type(e).__name__}"
                continue
            if status == 200 and download_param:
                break
            last = "cdn-upload-no-param"
            download_param = None
        if not download_param:
            fail(last)

        item = build_item(kind, download_param, aes_hex, len(plain),
                          cipher_size, os.path.basename(path))
        items = []
        if caption:
            items.append({"type": 1, "text_item": {"text": caption}})
        items.append(item)
        for it in items:
            body = {"msg": {"from_user_id": "", "to_user_id": bound,
                            "client_id": f"muse-weixin-{uuid.uuid4().hex}",
                            "message_type": 2, "message_state": 2,
                            "context_token": context_token,
                            "item_list": [it]},
                    "base_info": BASE_INFO}
            try:
                resp = api_post(baseurl, token, uin_b64,
                                "/ilink/bot/sendmessage", body)
            except Exception as e:
                fail(f"sendmessage-{type(e).__name__}")
            if resp.get("ret") not in (None, 0):
                fail(f"sendmessage-ret-{resp.get('ret')}")
        progress[pkey] = int(time.time())
        fd = os.open(progress_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                     0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(progress, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(progress_path, 0o600)
    _log("media_send", "ok",
         {"message_id": mid, "stage": "sent", "actor": "responder",
          "kind": kind, "duration_ms": int((time.time() - _T0) * 1000)})
    print("SENT")


if __name__ == "__main__":
    main()
