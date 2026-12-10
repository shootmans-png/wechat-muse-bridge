#!/usr/bin/env python3
"""Download + decrypt one WeChat media message by message_id.

Kinds: image (2), file (4), video (5), voice (3, fallback helper only:
normal path uses WeChat transcription and never downloads voice;
deepseek_asr.py calls this only when standby ASR is triggered).
Usage: python3 media_download.py <message_id>
Prints one JSON line: {"media_kind": ..., "path": <file>,
"wechat_text": <str or null>,
file adds "file_name"/"size"; video adds "frame_path"/"metadata"}
or {"error": <reason>} on failure. Never prints any token.
Video: Luna cannot watch video directly; a first frame (ffmpeg) plus
ffprobe metadata are extracted so she can describe it honestly.
File names are sanitized (basename only, no traversal) and saved as
media/<message_id>-<safe_name>, 0600.

Media format (verified live 2026-12-08):
- image/file/video items carry media.full_url
  (WeChat CDN download link) and an aeskey (32 hex chars = AES-128 key).
- The downloaded bytes are AES-128-ECB encrypted with that key.
  (CBC only decrypts the first block; ECB decrypts the whole file.)
- Images decrypt to JPEG or PNG.

Security (M1/M4/M7):
- Downloads only from *.cdn.weixin.qq.com, and the final effective URL
  after redirects must still be on that host; max 20 MB.
- The AES key never goes on argv: it is piped to node
  tools/aes_ecb_decrypt.js on stdin (openssl enc has no key-file/stdin
  option for -K, and -pass file: derives a different key via KDF, so it
  cannot decrypt a raw-key ciphertext -- verified 2026-12-08).
- All files this script creates (encrypted download, decrypted output,
  outputs) are 0600 from the start, and media/ itself is 0700.
"""
import base64
import json
import os
import re
import subprocess
import sys
from urllib.parse import quote, urlparse

BASE = os.path.expanduser("~/workspace/wechat-bridge")
MEDIA_DIR = os.path.join(BASE, "media")
TOOLS_DIR = os.path.join(BASE, "tools")
MAX_BYTES = 20000000  # 20 MB


def fail(reason):
    print(json.dumps({"error": reason}, ensure_ascii=False))
    sys.exit(1)


def create_0600(path):
    """Create/truncate a file so it is 0600 from the start."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)


def safe_file_name(name):
    """Basename only, no traversal/control chars, capped length."""
    name = os.path.basename((name or "").replace("\\", "/"))
    name = re.sub(r'[\x00-\x1f\x7f/:*?"<>|]', "_", name).strip(" .")
    if not name:
        return "file.bin"
    if len(name) > 120:
        stem, ext = os.path.splitext(name)
        name = stem[:120 - len(ext)] + ext
    return name


def parse_aes_hex(item, media):
    """Return 32-char hex key. Image aeskey hex wins; media.aes_key is
    base64 of either the hex string or the raw 16 key bytes."""
    direct = item.get("aeskey") or ""
    if re.fullmatch(r"[0-9a-fA-F]{32}", direct):
        return direct.lower()
    raw = base64.b64decode(media.get("aes_key") or "")
    if len(raw) == 16:
        return raw.hex()
    text = raw.decode()
    if re.fullmatch(r"[0-9a-fA-F]{32}", text):
        return text.lower()
    raise ValueError("bad aes key")


def cdn_host_ok(url):
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "cdn.weixin.qq.com" or host.endswith(".cdn.weixin.qq.com")


def main():
    if len(sys.argv) < 2:
        fail("usage: media_download.py <message_id>")
    try:
        mid = int(sys.argv[1])
    except ValueError:
        fail("bad message_id")
    os.makedirs(MEDIA_DIR, mode=0o700, exist_ok=True)
    os.chmod(MEDIA_DIR, 0o700)

    msg = None
    try:
        with open(os.path.join(BASE, "inbox.jsonl"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                m = rec.get("message") or {}
                if m.get("message_id") == mid:
                    msg = m
                    wechat_text = rec.get("text") or ""
                    break
    except FileNotFoundError:
        fail("inbox.jsonl not found")
    if msg is None:
        fail("message not found in inbox")

    item = None
    kind = None
    for it in msg.get("item_list") or []:
        for type_no, field, k in ((2, "image_item", "image"),
                                  (3, "voice_item", "voice"),
                                  (4, "file_item", "file"),
                                  (5, "video_item", "video")):
            if it.get("type") == type_no and it.get(field):
                item, kind = it.get(field), k
                break
        if item is not None:
            break
    if item is None:
        fail("no media item in message")
    media = item.get("media") or {}
    url = media.get("full_url")
    if not url and media.get("encrypt_query_param"):
        url = ("https://novac2c.cdn.weixin.qq.com/c2c/download"
               f"?encrypted_query_param={quote(media['encrypt_query_param'])}")
    if not url:
        fail("media has no full_url or encrypt_query_param")
    # M7: only WeChat CDN hosts, before any request is made.
    if not cdn_host_ok(url):
        fail("media url host not *.cdn.weixin.qq.com")
    try:
        aes_hex = parse_aes_hex(item, media)
    except Exception:
        fail("bad aes_key")

    enc_path = os.path.join(MEDIA_DIR, f"{mid}.enc")
    create_0600(enc_path)
    r = subprocess.run(
        ["curl", "-s", "--retry", "3", "-L", "--max-filesize", str(MAX_BYTES),
         "-w", "\n%{url_effective}", "-o", enc_path, url],
        capture_output=True, text=True, timeout=60,
    )
    if r.returncode != 0 or not os.path.exists(enc_path) or os.path.getsize(enc_path) == 0:
        reason = r.stderr.strip()[:200]
        if r.returncode == 63:
            reason = "file exceeds 20MB limit"
        fail(f"download failed: {reason}")
    if os.path.getsize(enc_path) > MAX_BYTES:
        try:
            os.remove(enc_path)
        except OSError:
            pass
        fail("downloaded file exceeds 20MB limit")
    # M7: no cross-domain redirects -- the final URL must still be CDN.
    eff_lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
    if eff_lines and not cdn_host_ok(eff_lines[-1]):
        try:
            os.remove(enc_path)
        except OSError:
            pass
        fail("redirect left *.cdn.weixin.qq.com")

    # Decrypt to a temp name first; the real extension is decided by the
    # decrypted magic bytes (L5: JPEG or PNG). Key via stdin, never argv.
    tmp_path = os.path.join(MEDIA_DIR, f"{mid}.tmp")
    create_0600(tmp_path)
    r = subprocess.run(
        ["node", os.path.join(TOOLS_DIR, "aes_ecb_decrypt.js"),
         enc_path, tmp_path],
        input=aes_hex.encode(), capture_output=True, timeout=60,
    )
    if r.returncode != 0:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        fail(f"decrypt failed: {r.stderr.decode(errors='replace').strip()[:200]}")
    try:
        os.remove(enc_path)
    except OSError:
        pass

    result = {"media_kind": kind, "wechat_text": wechat_text or None}
    if kind == "image":
        with open(tmp_path, "rb") as f:
            head = f.read(8)
        if head[:2] == b"\xff\xd8":
            out_path = os.path.join(MEDIA_DIR, f"{mid}.jpg")
        elif head[:4] == b"\x89PNG":
            out_path = os.path.join(MEDIA_DIR, f"{mid}.png")
        else:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            fail("decrypted image is not JPEG or PNG")
        os.replace(tmp_path, out_path)
        os.chmod(out_path, 0o600)
        result["path"] = out_path
    elif kind == "file":
        safe = safe_file_name(item.get("file_name"))
        out_path = os.path.join(MEDIA_DIR, f"{mid}-{safe}")
        os.replace(tmp_path, out_path)
        os.chmod(out_path, 0o600)
        result["path"] = out_path
        result["file_name"] = safe
        result["size"] = os.path.getsize(out_path)
    elif kind == "video":
        with open(tmp_path, "rb") as f:
            head = f.read(16)
        if head[4:8] == b"ftyp":
            ext = ".mov" if head[8:12] in (b"qt  ",) else ".mp4"
        elif head[:4] == b"\x1a\x45\xdf\xa3":
            ext = ".webm"
        elif head[:4] == b"RIFF":
            ext = ".avi"
        else:
            ext = ".mp4"
        out_path = os.path.join(MEDIA_DIR, f"{mid}{ext}")
        os.replace(tmp_path, out_path)
        os.chmod(out_path, 0o600)
        result["path"] = out_path
        result["size"] = os.path.getsize(out_path)
        # First frame + metadata; Luna cannot watch video directly.
        frame_path = os.path.join(MEDIA_DIR, f"{mid}-frame.jpg")
        create_0600(frame_path)
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", "0.5", "-i", out_path,
             "-frames:v", "1", frame_path],
            capture_output=True, text=True, timeout=60)
        if r.returncode == 0 and os.path.getsize(frame_path) > 0:
            os.chmod(frame_path, 0o600)
            result["frame_path"] = frame_path
        else:
            result["frame_path"] = None
        meta = {}
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height:format=duration",
             "-of", "json", out_path],
            capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            try:
                probe = json.loads(r.stdout)
                stream = (probe.get("streams") or [{}])[0]
                meta = {"codec": stream.get("codec_name"),
                        "width": stream.get("width"),
                        "height": stream.get("height"),
                        "duration_sec": float(
                            (probe.get("format") or {}).get("duration") or 0)}
            except Exception:
                meta = {}
        result["metadata"] = meta
    elif kind == "voice":
        with open(tmp_path, "rb") as f:
            head = f.read(16)
        if b"#!SILK_V3" not in head:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            fail("decrypted voice is not Silk v3")
        out_path = os.path.join(MEDIA_DIR, f"{mid}.silk")
        os.replace(tmp_path, out_path)
        os.chmod(out_path, 0o600)
        result["path"] = out_path
        result["size"] = os.path.getsize(out_path)
    else:
        fail("unsupported media kind")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
