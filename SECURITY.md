# Security / 安全

## Reporting / 报告问题

Please do not publish tokens, session files, QR codes, chat logs, or personal data in a public issue. If a report contains sensitive material, remove it first and describe the issue with redacted logs.

请不要在公开 issue 中发布 token、session 文件、二维码、聊天记录或个人数据。如需提供日志，请先脱敏。

## Operator responsibilities / 运维者责任

- Treat `state/session.json` like a password.
- Use a dedicated or backup WeChat account.
- Run only one poller per account/session.
- Keep the runtime data directory private and outside version control.

- 把 `state/session.json` 当作密码。
- 使用专用或备用微信账号。
- 同一账号/session 只运行一个 poller。
- 运行数据目录保持私密，不纳入版本控制。
