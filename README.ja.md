# wechat-muse-bridge

[English](README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Rust](https://img.shields.io/badge/Rust-2024-orange.svg)
![Status](https://img.shields.io/badge/status-0.1.0-blue.svg)

**WeChat から Muse に指示を。新しいアプリを開かず、メッセージを送るだけで AI アシスタントが働き始めます。** `wechat-muse-bridge` は、安全性を重視した iLink Bot プロトコル用 Rust ブリッジです。QR バインド、ロングポーリング受信、重複排除、常駐デーモン、そして自分のエージェントやスクリプト、サービスが返信を生成できる外部 responder インターフェースを備えています。毎日使うチャットアプリから個人アシスタントを操作したい人のためのプロジェクトです。元の Luna 運用で使われた Python 補助スクリプトも含まれます。

これは非公式のコミュニティプロジェクトであり、Tencent、WeChat、Meta とは関係ありません。

## 状態

- `rust/` が主な実装です。
- `python-aux/` にはメディア処理、入力中表示、ヘルスチェック、ミラーリングなどの参考スクリプトが含まれます。すぐに使える完成パッケージではなく、一部は元の `~/workspace/wechat-bridge` レイアウトを前提としています。
- ブリッジ自体は返信文を生成しません。デーモンモードでは、運用者が設定した外部 responder コマンドが返信を生成します。

## 安全性

- 専用または予備の WeChat アカウントを使ってください。自動化にはアカウントリスクが伴う場合があります。
- 1 つのアカウント/session に対して poller は 1 つだけ実行してください。
- `state/session.json` はパスワードと同等に扱ってください。session、token、QR コード、チャットログ、メディアをコミットしないでください。
- 実アカウントをバインドする前にコードを確認してください。

## ビルド

```bash
cd rust
cargo build --release
```

バイナリは `target/release/wechat-bridge-rs` です。

## 基本コマンド

```bash
# リクエスト構築をオフラインで検証（ネットワークなし）
./target/release/wechat-bridge-rs login --dry-run

# ローカル状態のみ表示。token は表示しません
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs status

# 実際の QR バインド。専用/予備アカウントのみ使用してください。
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs login --bind

# メッセージを受信して inbox.jsonl に記録
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve

# 外部 responder コマンドを使う常駐モード
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve --daemon --responder '/path/to/responder.sh'
```

responder は stdin から `message_id`、`from_user_id`、`text`、`received_at` を含む JSON オブジェクトを受け取ります。stdout を trim した内容が返信として送信されます。受信 context token は responder に渡されません。

## データディレクトリ

`WECHAT_BRIDGE_DIR` で実行時データの保存先を指定します。`state/session.json`、`state/seen.json`、`inbox.jsonl`、`replied.jsonl`、`qr.png` などが含まれる場合があります。このディレクトリは非公開にし、バージョン管理に入れないでください。

## ライセンス

MIT。[LICENSE](LICENSE) を参照してください。
