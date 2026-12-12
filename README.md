# wechat-muse-bridge

[English](README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Rust](https://img.shields.io/badge/Rust-2024-orange.svg)
![Status](https://img.shields.io/badge/status-0.3.1-blue.svg)

**Command Muse from WeChat—no new app to open, just send a message and let your AI assistant get to work.** `wechat-muse-bridge` is a safety-conscious Rust bridge for the iLink Bot protocol: QR binding, long-poll message receiving, deduplication, an always-on daemon, and a clean external responder interface that lets your own agent, script, or service generate replies. It is built for people who want to command a personal assistant from the chat app they already use every day, without handing reply generation to the transport layer. Python helper scripts from the original Luna deployment are included for media handling, typing indicators, health checks, mirroring, and operations.

**把微信变成 AI 助手MUSE的远程入口：不用打开新 App，发一句话，就能让 Muse 开始干活。** `wechat-muse-bridge` 是一个注重安全的 Rust iLink Bot 协议桥：支持扫码绑定、长轮询收消息、消息去重、常驻守护模式，并提供清晰的外部 responder 接口，让你自己的 Agent、脚本或服务负责生成回复。它适合希望在每天都在用的微信里指挥个人助手的人：传输层只负责可靠收发，不替你编造回复。仓库还附带 Luna 原部署使用的 Python 辅助脚本，覆盖媒体处理、输入状态、健康检查、镜像和运维。

This is an unofficial community project. It is not affiliated with Tencent, WeChat, or Meta.

## Why this exists

Many agent setups are powerful but awkward to reach. This project keeps the entry point simple: send a WeChat message, let your own responder do the thinking, and receive the reply in the same conversation. The bridge focuses on transport reliability and safety boundaries instead of becoming another all-in-one bot framework.

## Features

- QR binding for the iLink Bot protocol
- Long-poll receiving with cursor persistence and deduplication
- Always-on daemon mode with immediate per-message handling
- External responder interface over stdin/stdout JSON
- Typing indicator and Markdown filtering in daemon mode
- Context-token handling that avoids passing the token to the responder
- Local status and offline dry-run validation
- Python helper scripts for media, health checks, mirroring, and operations
- Send idempotency: an exact duplicate reply prints `ALREADY-SENT` and sends nothing
- Task tickets for work the responder cannot do itself (e.g. browser tasks), with polling and one-line status
- Structured run log, change audit trail, weekly metrics, and log rotation for self-maintenance
- Optional, default-off Qwen3-ASR voice transcription helper and a Silk-to-WAV decoder

## Architecture

```text
WeChat iLink  ->  Rust listener/daemon  ->  your responder command
                      |                            |
                      +---- inbox / state <--------+
                      |
                      +---- reply back to WeChat
```

## Operating model and what's new (2026-12-12)

The responder answers directly and fast; heavy or long work runs in parallel sub-agents so the chat entry never blocks. Only work the responder cannot do itself — browser tasks and similar handovers — goes through task tickets.

- **Task tickets** (`python-aux/task_submit.py`, `task_poll.py`, `task_status.py`): atomic JSON tickets (tmp file + rename, mode 0600), deduplicated by message ID, original text copied verbatim. Polling reports progress, results, waiting-for-approval, timeouts, and stale heartbeats, each event once; status prints a one-line summary of unfinished tasks.
- **Send idempotency**: `responder_send.py` / `followup_send.py` check prior send records; an exact duplicate prints `ALREADY-SENT` and sends nothing, so retries cannot double-reply.
- **Atomic heartbeats**: heartbeat and state files are written via tmp file + rename, so health checks never read a half-written file.
- **Self-maintenance loop** — log → propose → operator confirms → change → test → audit → metrics:
  - `run_log.py`: one append-only structured JSONL run log; credential-looking keys are redacted before writing.
  - `audit_trail.py`: every change records who / when / what / why / test result / rollback path at change time.
  - `weekly_metrics.py`: offline, counts-only weekly numbers (reply latency, structured events, alerts, failure markers); never prints message text, IDs, or tokens.
  - `rotate_logs.py`: dry-run by default; copytruncate rotation of oversized plain-text logs, preserving the live file's inode so writers keep logging without a restart. Record files (inbox/replied/mirror JSONL) are never rotated here.
- **Voice helpers**: `qwen_asr.py` is a default-off Alibaba Qwen3-ASR-Flash transcription helper — with no operator-supplied credential it makes no network call and the caller falls back to WeChat's own transcription. `python-aux/tools/silk_to_wav.js` decodes WeChat Silk v3 voice files to WAV (24 kHz default).
- **Tests**: new offline tests cover task tickets, the audit fixes, and the Qwen ASR helper (`python-aux/tests/test_task_tickets.py`, `test_audit_fixes.py`, `test_qwen_asr.py`).

- **Framework hardening (P0/P1, 0.3.0)**: unified task registry with stage gates (`task_advance.py`), an approval gate that notifies the operator before an approval card blocks work (`approval_notify.py`), and a singleton responder lease (`responder_lease.py`) so only one responder instance owns replies.
- **Heartbeat split**: agent heartbeat vs script heartbeat are tracked separately (`responder_heartbeat.py`), keepalive respawns are capped, the registry judges "down" from both signals, and only the responder renews the lease — a live script can no longer mask a dead agent.
- **Send IPC connection reuse**: replies go through the long-running daemon over a local socket with a reused connection instead of a fresh connection per reply, with automatic fallback (`rust/tests/e2e_send_ipc.sh`, `python-aux/tests/test_send_ipc.py`).
- **Deep optimization**: bounded check-state, a duplicate-detection window, heartbeat throttling, and tail scans instead of full-file rescans, so long-running deployments stay fast as logs grow.
- Removed the legacy coordinator `pending.py`; task tickets are the single queue.
- **Cleanup group 2 (0.3.1)**: retention/rotation extended to mirror/task/media archives with context-token retention limits, a split first-replied/closed message ledger with counted silent drops, richer weekly metrics with verdict thresholds, wider `self_heal.py` checks (alert-only), a one-command change gate (`bridge_change.py`: full tests → audit → commit), daily state snapshots with restore drill (`state_snapshot.py`), ticket rule fields validated on close, and mirror delivery moved off the responder's serial path to async batch drain. New offline tests: `python-aux/tests/test_cleanup_group2.py`.

See [CHANGELOG.md](CHANGELOG.md) for the release notes.

## Try the offline check

```bash
cd rust
cargo build --release
./target/release/wechat-bridge-rs login --dry-run
```

Expected ending:

```text
DRY-RUN PASSED: all request shapes match protocol_zh_CN.md.
Nothing was sent, no QR was fetched, nothing was bound.
```

## Status

- `rust/` is the main implementation.
- `python-aux/` contains reference helper scripts for media handling, typing indicators, health checks, mirroring, and related operations. They are not a turnkey package and some assume the original `~/workspace/wechat-bridge` layout.
- The bridge never invents reply text. In daemon mode, replies come from an external responder command configured by the operator.

## Safety first

- Use a dedicated or backup WeChat account. Automation may carry account risk.
- Run only one poller for an account/session.
- Treat `state/session.json` like a password. Never commit session files, tokens, QR codes, chat logs, or media.
- Review the code before binding a real account.

## Build

```bash
cd rust
cargo build --release
```

The binary is `target/release/wechat-bridge-rs`.

## Basic commands

```bash
# Validate request construction offline; no network call
./target/release/wechat-bridge-rs login --dry-run

# Local status only; does not print tokens
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs status

# Real QR bind. Use only with a dedicated/backup account.
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs login --bind

# Receive messages into inbox.jsonl
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve

# Always-on mode with an external responder command
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve --daemon --responder '/path/to/responder.sh'
```

The responder receives one JSON object on stdin with `message_id`, `from_user_id`, `text`, and `received_at`. Its trimmed stdout is sent as the reply. The inbound context token is not passed to the responder.

## Data directory

Set `WECHAT_BRIDGE_DIR` to control where runtime files are stored. Runtime data may include `state/session.json`, `state/seen.json`, `inbox.jsonl`, `replied.jsonl`, and `qr.png`. Keep this directory private and outside version control.

## FAQ

**Is this official?** No. It is an unofficial community project.

**Can I use my main WeChat account?** A dedicated or backup account is strongly recommended.

**Does the bridge generate replies by itself?** No. Your responder command generates replies; the bridge transports messages.

**Can I run multiple pollers?** No. Run one poller per account/session.

## Contributing

Issues and pull requests are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) first.

## License

MIT. See [LICENSE](LICENSE).
