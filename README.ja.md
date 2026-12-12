# wechat-muse-bridge

[English](README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Rust](https://img.shields.io/badge/Rust-2024-orange.svg)
![Status](https://img.shields.io/badge/status-0.3.1-blue.svg)

**WeChat から Muse に指示を。新しいアプリを開かず、メッセージを送るだけで AI アシスタントが働き始めます。** `wechat-muse-bridge` は、安全性を重視した iLink Bot プロトコル用 Rust ブリッジです。QR バインド、ロングポーリング受信、重複排除、常駐デーモン、そして自分のエージェントやスクリプト、サービスが返信を生成できる外部 responder インターフェースを備えています。毎日使うチャットアプリから個人アシスタントを操作したい人のためのプロジェクトです。元の Luna 運用で使われた Python 補助スクリプトも含まれます。

これは非公式のコミュニティプロジェクトであり、Tencent、WeChat、Meta とは関係ありません。

## 運用モデルと今回の更新（2026-12-12）

responder は直接・高速に返信し、重い作業や長時間の作業は並行サブエージェントに任せてチャット入口を止めません。ブラウザ作業など responder 自身ではできない引き継ぎだけがタスクチケットを通ります。

- **タスクチケット**（`python-aux/task_submit.py`、`task_poll.py`、`task_status.py`）：アトミックに書かれる JSON チケット（一時ファイル＋リネーム、0600）、メッセージ ID で重複排除、原文はそのまま保存。ポーリングは進捗・結果・承認待ち・タイムアウト・ハートビート途絶を各一度だけ報告し、ステータスは未完了タスクを一行で要約します。
- **送信の冪等性**：`responder_send.py` / `followup_send.py` は送信履歴を確認し、完全な重複は `ALREADY-SENT` と表示して送信しません。再試行で二重返信になりません。
- **アトミックなハートビート**：ハートビートと状態ファイルは一時ファイル＋リネームで書かれるため、ヘルスチェックが書きかけのファイルを読むことはありません。
- **自己保守・進化ループ**——ログ → 提案 → 運用者が確認 → 変更 → テスト → 監査 → メトリクス：
  - `run_log.py`：追記専用の構造化 JSONL 実行ログ。認証情報らしきキーは書き込み前にマスクされます。
  - `audit_trail.py`：すべての変更について、誰が／いつ／何を／なぜ／テスト結果／ロールバック手順を変更時点で記録します。
  - `weekly_metrics.py`：オフラインで数値のみの週次メトリクス（返信レイテンシ、構造化イベント、アラート、失敗マーカー）。メッセージ本文・ID・token は決して表示しません。
  - `rotate_logs.py`：既定は dry-run。大きくなったプレーンテキストログを copytruncate でローテーションし、inode を保つため書き手は再起動なしで記録を続けられます。inbox/replied/mirror などの記録ファイルは対象外です。
- **音声ヘルパー**：`qwen_asr.py` は既定オフの Alibaba Qwen3-ASR-Flash 文字起こしヘルパーです。運用者が認証情報を用意しなければネットワーク接続せず、呼び出し側は WeChat 自身の文字起こしにフォールバックします。`python-aux/tools/silk_to_wav.js` は WeChat Silk v3 音声を WAV にデコードします（既定 24 kHz）。
- **テスト**：タスクチケット、監査修正、Qwen ASR ヘルパーのオフラインテストを追加（`python-aux/tests/test_task_tickets.py`、`test_audit_fixes.py`、`test_qwen_asr.py`）。

- **フレームワーク強化（P0/P1、0.3.0）**：ステージゲート付き統一タスクレジストリ（`task_advance.py`）、承認カードが作業を止める前に運用者へ通知する承認ゲート（`approval_notify.py`）、responder のシングルトンリース（`responder_lease.py`）により、返信を担当するのは常に1インスタンスだけです。
- **ハートビート分離**：エージェントとスクリプトのハートビートを分けて追跡し（`responder_heartbeat.py`）、keepalive の再起動回数に上限を設け、レジストリは両信号で「ダウン」を判定し、リースを更新できるのは responder だけです。スクリプトが生きていても死んだエージェントを隠せません。
- **送信 IPC の接続再利用**：返信はローカルソケット経由で常駐デーモンを通し、接続を再利用します。返信ごとの新規接続は不要で、失敗時は自動フォールバックします（`rust/tests/e2e_send_ipc.sh`、`python-aux/tests/test_send_ipc.py`）。
- **深い最適化**：有界な check-state、重複検出ウィンドウ、ハートビートのスロットリング、全体再スキャンの代わりの末尾スキャンにより、ログが育っても高速なままです。
- 旧コーディネーター `pending.py` を削除。タスクチケットが唯一のキューです。
- **クリーンアップ第2組（0.3.1）**：保持/ローテーションを mirror/タスク/メディアのアーカイブへ拡張し context token に保持期限を設定、メッセージ台帳を first_replied/closed に分離して静かな破棄をカウント、週次メトリクスに次元と判定しきい値を追加、`self_heal.py` の検出を拡大（アラートのみ）、1コマンド変更ゲート（`bridge_change.py`：全テスト → 監査 → commit）、state の日次スナップショットと復旧演習（`state_snapshot.py`）、タスクチケットのルールフィールドとクローズ時検証、ミラー配送を responder の直列経路から非同期バッチ排出へ移動。新しいオフラインテスト：`python-aux/tests/test_cleanup_group2.py`。

リリースノートは [CHANGELOG.md](CHANGELOG.md) を参照してください。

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
