#!/usr/bin/env python3
"""Offline tests for media send/receive helpers. No network, no secrets."""
import base64
import importlib.util
import os
import sys

BASE = os.path.expanduser("~/workspace/wechat-bridge")


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(BASE, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dl = load("media_download")
sm = load("send_media")

# safe_file_name: traversal, separators, control chars, empty, long
assert dl.safe_file_name("../../etc/passwd") == "passwd"
assert dl.safe_file_name("a/b\\c:d*e?f.txt") == "c_d_e_f.txt"
assert dl.safe_file_name("") == "file.bin"
assert dl.safe_file_name("报告 2026.pdf") == "报告 2026.pdf"
assert len(dl.safe_file_name("x" * 200 + ".pdf")) <= 120

# parse_aes_hex: hex-string b64, raw-bytes b64, image aeskey priority
hexkey = "0123456789abcdef" * 2
assert dl.parse_aes_hex({}, {"aes_key": base64.b64encode(
    hexkey.encode()).decode()}) == hexkey
assert dl.parse_aes_hex({}, {"aes_key": base64.b64encode(
    bytes.fromhex(hexkey)).decode()}) == hexkey
assert dl.parse_aes_hex({"aeskey": hexkey.upper()},
                        {"aes_key": "AAAA"}) == hexkey

# padded size / kind detection / item construction
assert sm.padded_size(0) == 16 and sm.padded_size(16) == 32
assert sm.padded_size(17) == 32
assert sm.detect_kind("a.JPG") == "image"
assert sm.detect_kind("a.wav") == "file"
assert sm.detect_kind("a.pdf") == "file"
assert sm.detect_kind("a.mp4") == "video"
img = sm.build_item("image", "dp", hexkey, 100, 112, "a.jpg")
assert img["type"] == 2 and img["image_item"]["mid_size"] == 112
assert base64.b64decode(img["image_item"]["media"]["aes_key"]).decode() == hexkey
f = sm.build_item("file", "dp", hexkey, 100, 112, "a.pdf")
assert f["type"] == 4 and f["file_item"]["len"] == "100"
print("ALL PASS")
