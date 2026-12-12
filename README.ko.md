# wechat-muse-bridge

[English](README.md) | [简体中文](README.zh-CN.md) | [日本語](README.ja.md) | [한국어](README.ko.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Rust](https://img.shields.io/badge/Rust-2024-orange.svg)
![Status](https://img.shields.io/badge/status-0.3.1-blue.svg)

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

- **프레임워크 강화(P0/P1, 0.3.0)**: 단계 게이트가 있는 통합 태스크 레지스트리(`task_advance.py`), 승인 카드가 작업을 막기 전에 운영자에게 알리는 승인 게이트(`approval_notify.py`), responder 싱글턴 리스(`responder_lease.py`)로 답장을 맡는 인스턴스는 항상 하나뿐입니다.
- **하트비트 분리**: 에이전트 하트비트와 스크립트 하트비트를 따로 추적하고(`responder_heartbeat.py`), keepalive 재시작 횟수에 상한을 두며, 레지스트리는 두 신호로 "다운"을 판단하고, 리스는 responder만 갱신할 수 있습니다. 스크립트가 살아 있어도 죽은 에이전트를 가릴 수 없습니다.
- **전송 IPC 연결 재사용**: 답장은 로컬 소켓으로 상주 데몬을 거치며 연결을 재사용합니다. 답장마다 새 연결을 만들지 않고 실패 시 자동 폴백합니다(`rust/tests/e2e_send_ipc.sh`, `python-aux/tests/test_send_ipc.py`).
- **심층 최적화**: 유계 check-state, 중복 감지 윈도우, 하트비트 스로틀링, 전체 재스캔 대신 꼬리 스캔으로 로그가 커져도 속도를 유지합니다.
- 구 코디네이터 `pending.py` 제거. 태스크 티켓이 유일한 큐입니다.
- **정리 그룹 2(0.3.1)**: 보관/로테이션을 mirror/태스크/미디어 아카이브로 확장하고 context token 보관 기한 설정, 메시지 원장을 first_replied/closed로 분리하고 조용한 폐기를 카운트, 주간 지표에 차원과 판정 임계값 추가, `self_heal.py` 점검 확대(알림만), 한 명령 변경 게이트(`bridge_change.py`: 전체 테스트 → 감사 → commit), state 일일 스냅샷과 복구 훈련(`state_snapshot.py`), 태스크 티켓 규칙 필드와 종료 시 검증, 미러 전달을 responder 직렬 경로에서 비동기 배치 배출로 이동. 새 오프라인 테스트: `python-aux/tests/test_cleanup_group2.py`.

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
