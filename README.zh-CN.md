# wechat-muse-bridge

[English](README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Rust](https://img.shields.io/badge/Rust-2024-orange.svg)
![Status](https://img.shields.io/badge/status-0.3.1-blue.svg)

**把微信变成 AI 助手MUSE的远程入口：不用打开新 App，发一句话，就能让 Muse 开始干活。** `wechat-muse-bridge` 是一个注重安全的 Rust iLink Bot 协议桥：支持扫码绑定、长轮询收消息、消息去重、常驻守护模式，并提供清晰的外部 responder 接口，让你自己的 Agent、脚本或服务负责生成回复。它适合希望在每天都在用的微信里指挥个人助手的人：传输层只负责可靠收发，不替你编造回复。仓库还附带 Luna 原部署使用的 Python 辅助脚本，覆盖媒体处理、输入状态、健康检查、镜像和运维。

**Command Muse from WeChat—no new app to open, just send a message and let your AI assistant get to work.** `wechat-muse-bridge` is a safety-conscious Rust bridge for the iLink Bot protocol: QR binding, long-poll message receiving, deduplication, an always-on daemon, and a clean external responder interface that lets your own agent, script, or service generate replies. It is built for people who want to command a personal assistant from the chat app they already use every day, without handing reply generation to the transport layer.

这是非官方社区项目，与腾讯、微信或 Meta 无关联。

## 为什么做这个

很多 Agent 系统能力很强，但入口不顺手。这个项目把入口做简单：在微信里发一句话，让你自己的 responder 负责思考，再把回复送回同一对话。桥接程序专注传输可靠性和安全边界，不做又一个大而全的 Bot 框架。

## 功能

- iLink Bot 协议扫码绑定
- 长轮询收消息，游标持久化与消息去重
- 常驻守护模式，消息到达后立即逐条处理
- 通过 stdin/stdout JSON 接入外部 responder
- 守护模式支持输入状态提示和 Markdown 过滤
- context token 不传给 responder，降低泄露面
- 本地状态查看与离线 dry-run 验证
- 附带媒体、健康检查、镜像和运维 Python 辅助脚本
- 发送幂等：完全相同的重复回复只打印 `ALREADY-SENT`，不再发送
- 任务票据：responder 自己做不了的工作（如浏览器任务）才转交，带轮询与一行状态汇总
- 结构化运行日志、变更审计记录、周度指标与日志轮转，支撑自我维护
- 可选、默认关闭的 Qwen3-ASR 语音转写辅助与 Silk 转 WAV 工具

## 架构

```text
微信 iLink  ->  Rust 监听/守护程序  ->  你的 responder 命令
                      |                            |
                      +---- inbox / state <--------+
                      |
                      +---- 回复发回微信
```

## 运行模式与本次更新（2026-12-12）

responder 直接、快速回复；重活/长任务交给并行子 Agent，聊天入口永不阻塞。只有 responder 自己做不了的工作——如浏览器任务等转交事项——才走任务票据。

- **任务票据**（`python-aux/task_submit.py`、`task_poll.py`、`task_status.py`）：原子写入的 JSON 票据（临时文件 + 改名，权限 0600），按消息 ID 去重，原文逐字保存。轮询报告进度、结果、等待批准、超时与心跳过期，每类事件只报一次；状态命令一行汇总未完成任务。
- **发送幂等**：`responder_send.py` / `followup_send.py` 先查既往发送记录；完全相同的重复回复只打印 `ALREADY-SENT`、不再发送，重试不会造成重复回复。
- **原子心跳**：心跳与状态文件经临时文件 + 改名写入，健康检查永远读不到写一半的文件。
- **自我维护/进化闭环**——日志 → 提案 → 运维者确认 → 变更 → 测试 → 审计 → 指标：
  - `run_log.py`：统一的追加式结构化 JSONL 运行日志；疑似凭据的键写入前自动脱敏。
  - `audit_trail.py`：每次变更在发生时记录谁/何时/改了什么/为什么/测试结果/回滚路径。
  - `weekly_metrics.py`：离线、只报数字的周度指标（回复延迟、结构化事件、告警、失败标记）；绝不打印消息正文、ID 或 token。
  - `rotate_logs.py`：默认 dry-run 只出计划；对过大的纯文本日志做 copytruncate 轮转，保留原文件 inode，写入方无需重启继续记日志。inbox/replied/mirror 等记录文件不在此轮转。
- **语音辅助**：`qwen_asr.py` 是默认关闭的阿里云 Qwen3-ASR-Flash 转写辅助——运维者未提供凭据时不联网，调用方回退到微信自带转写。`python-aux/tools/silk_to_wav.js` 把微信 Silk v3 语音解码为 WAV（默认 24 kHz）。
- **测试**：新增离线测试覆盖任务票据、审计修复与 Qwen ASR 辅助（`python-aux/tests/test_task_tickets.py`、`test_audit_fixes.py`、`test_qwen_asr.py`）。

- **框架加固（P0/P1，0.3.0）**：统一任务注册表 + 阶段门禁（`task_advance.py`）、批准门禁——批准卡阻塞工作前先通知运维者（`approval_notify.py`）、responder 单例租约（`responder_lease.py`），保证只有一个 responder 实例负责回复。
- **心跳拆分**：Agent 心跳与脚本心跳分开追踪（`responder_heartbeat.py`），keepalive 拉起次数有上限，注册表综合两个信号判断"已宕"，且只有 responder 能续租约——脚本活着再也掩盖不了 Agent 已死。
- **发送 IPC 连接复用**：回复经本地 socket 走常驻守护进程并复用连接，不再每条回复新建连接，失败自动回退（`rust/tests/e2e_send_ipc.sh`、`python-aux/tests/test_send_ipc.py`）。
- **深度优化**：有界 check-state、重复检测窗口、心跳节流、尾部扫描替代全文件重扫，日志越长运行越不拖慢。
- 移除旧协调者 `pending.py`；任务票据成为唯一队列。
- **第2组清理（0.3.1）**：保留/轮转扩展到 mirror/任务/媒体归档并给 context token 设保留期，消息账本拆分 first_replied/closed 且静默丢弃计数可见，周指标补维度与判定线，`self_heal.py` 检测加宽（只报警不自动改），一条命令变更门禁（`bridge_change.py`：全测试 → 审计 → commit），state 每日快照 + 恢复演练（`state_snapshot.py`），任务票据加规则字段并在关票时校验，镜像移出回复员串行路径改为异步批量搬运。新增离线测试：`python-aux/tests/test_cleanup_group2.py`。

发布说明见 [CHANGELOG.md](CHANGELOG.md)。

## 先试离线检查

```bash
cd rust
cargo build --release
./target/release/wechat-bridge-rs login --dry-run
```

预期结尾：

```text
DRY-RUN PASSED: all request shapes match protocol_zh_CN.md.
Nothing was sent, no QR was fetched, nothing was bound.
```

## 当前状态

- `rust/` 是主体实现。
- `python-aux/` 是媒体处理、输入状态、健康检查、镜像等参考辅助脚本，不是开箱即用的完整软件包；部分脚本假设原来的 `~/workspace/wechat-bridge` 目录结构。
- 桥接程序不会自行编造回复。守护模式下，回复来自运维者配置的外部 responder 命令。

## 安全优先

- 使用专用或备用微信账号。自动化可能带来账号风险。
- 同一账号/session 只运行一个 poller。
- 把 `state/session.json` 当作密码。不要提交 session、token、二维码、聊天记录或媒体文件。
- 绑定真实账号前先审阅代码。

## 构建

```bash
cd rust
cargo build --release
```

生成的程序是 `target/release/wechat-bridge-rs`。

## 基本命令

```bash
# 离线验证请求构造，不联网
./target/release/wechat-bridge-rs login --dry-run

# 只看本地状态，不打印 token
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs status

# 真实扫码绑定。仅使用专用/备用账号。
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs login --bind

# 接收消息并写入 inbox.jsonl
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve

# 常驻模式，使用外部 responder 命令回复
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve --daemon --responder '/path/to/responder.sh'
```

responder 会从 stdin 收到一个 JSON 对象，包含 `message_id`、`from_user_id`、`text` 和 `received_at`；其 stdout 去除首尾空白后作为回复发送。入站 context token 不会传给 responder。

## 数据目录

用 `WECHAT_BRIDGE_DIR` 指定运行数据目录。运行数据可能包括 `state/session.json`、`state/seen.json`、`inbox.jsonl`、`replied.jsonl` 和 `qr.png`。请保持该目录私密，不要纳入版本控制。

## 常见问题

**这是官方项目吗？** 不是，这是非官方社区项目。

**能用微信主号吗？** 强烈建议使用专用或备用账号。

**桥接程序会自己生成回复吗？** 不会。回复由你的 responder 命令生成，桥接程序只负责传输。

**能同时跑多个 poller 吗？** 不能。同一账号/session 只跑一个。

## 参与贡献

欢迎提交 issue 和 pull request。请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 和 [SECURITY.md](SECURITY.md)。

## 许可证

MIT。见 [LICENSE](LICENSE)。
