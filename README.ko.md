# wechat-muse-bridge

[English](README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Rust](https://img.shields.io/badge/Rust-2024-orange.svg)
![Status](https://img.shields.io/badge/status-0.2.0-blue.svg)

**WeChat에서 Muse에게 지시하세요. 새 앱을 열 필요 없이 메시지 하나면 AI 어시스턴트가 바로 일을 시작합니다.** `wechat-muse-bridge`는 안전을 중시한 iLink Bot 프로토콜용 Rust 브리지입니다. QR 연결, 롱폴링 수신, 중복 제거, 상주 데몬, 그리고 자신의 에이전트나 스크립트, 서비스가 답장을 생성할 수 있는 외부 responder 인터페이스를 제공합니다. 매일 사용하는 채팅 앱에서 개인 어시스턴트를 지시하고 싶은 사람을 위한 프로젝트입니다. 원래 Luna 운영에 사용된 Python 보조 스크립트도 포함되어 있습니다.

이 프로젝트는 비공식 커뮤니티 프로젝트이며 Tencent, WeChat 또는 Meta와 관련이 없습니다.

## 운영 모델과 이번 업데이트（2026-12-12）

responder는 직접·빠르게 답장하고, 무겁거나 오래 걸리는 작업은 병렬 서브 에이전트에 맡겨 채팅 입구가 막히지 않습니다. 브라우저 작업처럼 responder가 직접 할 수 없는 인수인계만 태스크 티켓을 거칩니다.

- **태스크 티켓**（`python-aux/task_submit.py`, `task_poll.py`, `task_status.py`）：원자적으로 기록되는 JSON 티켓(임시 파일 + 이름 변경, 0600), 메시지 ID로 중복 제거, 원문은 그대로 저장. 폴링은 진행 상황·결과·승인 대기·타임아웃·하트비트 중단을 각각 한 번씩 보고하고, 상태 명령은 미완료 태스크를 한 줄로 요약합니다.
- **전송 멱등성**：`responder_send.py` / `followup_send.py`는 전송 기록을 먼저 확인하며, 완전히 같은 중복 답장은 `ALREADY-SENT`만 출력하고 전송하지 않습니다. 재시도해도 중복 답장이 되지 않습니다.
- **원자적 하트비트**：하트비트와 상태 파일은 임시 파일 + 이름 변경으로 기록되므로 상태 점검이 쓰다 만 파일을 읽지 않습니다.
- **자가 유지·진화 루프**——로그 → 제안 → 운영자 확인 → 변경 → 테스트 → 감사 → 지표：
  - `run_log.py`：추가 전용 구조화 JSONL 실행 로그. 자격 증명으로 보이는 키는 기록 전에 마스킹됩니다.
  - `audit_trail.py`：모든 변경에 대해 누가/언제/무엇을/왜/테스트 결과/롤백 경로를 변경 시점에 기록합니다.
  - `weekly_metrics.py`：오프라인, 숫자만 보고하는 주간 지표(답장 지연, 구조화 이벤트, 알림, 실패 마커). 메시지 본문·ID·token은 절대 출력하지 않습니다.
  - `rotate_logs.py`：기본은 dry-run. 커진 일반 텍스트 로그를 copytruncate로 로테이션하며 inode를 유지해 기록자는 재시작 없이 계속 기록합니다. inbox/replied/mirror 같은 기록 파일은 대상이 아닙니다.
- **음성 도우미**：`qwen_asr.py`는 기본 꺼짐인 Alibaba Qwen3-ASR-Flash 전사 도우미입니다. 운영자가 자격 증명을 제공하지 않으면 네트워크에 접속하지 않고, 호출자는 WeChat 자체 전사로 폴백합니다. `python-aux/tools/silk_to_wav.js`는 WeChat Silk v3 음성을 WAV로 디코딩합니다(기본 24 kHz).
- **테스트**：태스크 티켓, 감사 수정, Qwen ASR 도우미에 대한 오프라인 테스트 추가(`python-aux/tests/test_task_tickets.py`, `test_audit_fixes.py`, `test_qwen_asr.py`).

릴리스 노트는 [CHANGELOG.md](CHANGELOG.md)를 참조하세요.

## 상태

- `rust/`가 주 구현입니다.
- `python-aux/`에는 미디어 처리, 입력 중 표시, 상태 점검, 미러링 등을 위한 참고용 스크립트가 들어 있습니다. 바로 사용할 수 있는 완성 패키지는 아니며, 일부 스크립트는 원래의 `~/workspace/wechat-bridge` 구조를 가정합니다.
- 브리지는 답장 내용을 스스로 만들지 않습니다. 데몬 모드에서는 운영자가 설정한 외부 responder 명령이 답장을 생성합니다.

## 안전 우선

- 전용 또는 예비 WeChat 계정을 사용하세요. 자동화에는 계정 위험이 따를 수 있습니다.
- 하나의 계정/session에는 poller를 하나만 실행하세요.
- `state/session.json`을 비밀번호처럼 취급하세요. session, token, QR 코드, 채팅 기록, 미디어를 커밋하지 마세요.
- 실제 계정을 연결하기 전에 코드를 검토하세요.

## 빌드

```bash
cd rust
cargo build --release
```

바이너리는 `target/release/wechat-bridge-rs`입니다.

## 기본 명령

```bash
# 네트워크 없이 요청 구성만 오프라인 검증
./target/release/wechat-bridge-rs login --dry-run

# 로컬 상태만 표시하며 token은 출력하지 않음
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs status

# 실제 QR 연결. 전용/예비 계정만 사용하세요.
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs login --bind

# 메시지를 수신해 inbox.jsonl에 기록
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve

# 외부 responder 명령을 사용하는 상주 모드
WECHAT_BRIDGE_DIR="$HOME/wechat-muse-bridge-data" ./target/release/wechat-bridge-rs serve --daemon --responder '/path/to/responder.sh'
```

responder는 stdin으로 `message_id`, `from_user_id`, `text`, `received_at`가 포함된 JSON 객체를 받습니다. stdout을 trim한 내용이 답장으로 전송됩니다. 수신 context token은 responder에 전달되지 않습니다.

## 데이터 디렉터리

`WECHAT_BRIDGE_DIR`로 런타임 데이터 저장 위치를 지정합니다. `state/session.json`, `state/seen.json`, `inbox.jsonl`, `replied.jsonl`, `qr.png` 등이 포함될 수 있습니다. 이 디렉터리는 비공개로 유지하고 버전 관리에 넣지 마세요.

## 라이선스

MIT. [LICENSE](LICENSE)를 참조하세요.
