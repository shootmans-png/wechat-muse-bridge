# Contributing / 参与贡献

Thanks for helping improve `wechat-muse-bridge`. / 感谢你帮助改进 `wechat-muse-bridge`。

## Before you start / 开始前

- Use a dedicated or backup WeChat account for any real-account test.
- Never commit session files, tokens, QR codes, chat logs, media, or personal data.
- 真实账号测试请使用专用或备用微信账号。
- 不要提交 session、token、二维码、聊天记录、媒体或个人数据。

## Development / 开发

```bash
cd rust
cargo test --locked
cargo build --release
```

Python helper scripts should at least pass syntax checks:

```bash
python3 -m compileall python-aux
```

## Pull requests / Pull Request

Please explain what changed, why it changed, how you tested it, and whether the change affects account safety, session handling, or message delivery.

请说明改了什么、为什么改、如何测试，以及是否影响账号安全、session 处理或消息投递。
