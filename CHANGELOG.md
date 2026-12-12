# Changelog

## 0.2.0 - 2026-12-12

Code update in commit `27fa822`; this entry and the README updates document it.

- Operating model: the responder answers directly and fast, heavy/long work runs in parallel sub-agents, and only work the responder cannot do itself (e.g. browser tasks) is handed over via task tickets.
- Task tickets (`python-aux/task_submit.py`, `task_poll.py`, `task_status.py`): atomic JSON tickets (tmp file + rename, mode 0600), deduplicated by message ID, original text verbatim; polling reports progress/results/waiting-for-approval/timeout/stale heartbeat once each; one-line unfinished-task status.
- Send idempotency: exact duplicate replies print `ALREADY-SENT` and send nothing (`responder_send.py`, `followup_send.py`).
- Atomic heartbeats/state writes (tmp file + rename) so health checks never read partial files.
- Self-maintenance/evolution loop (log → propose → operator confirms → change → test → audit → metrics):
  - `run_log.py`: append-only structured JSONL run log with credential-key redaction.
  - `audit_trail.py`: per-change record of who/when/what/why/test result/rollback path.
  - `weekly_metrics.py`: offline counts-only weekly metrics; never prints message text, IDs, or tokens.
  - `rotate_logs.py`: dry-run by default; copytruncate rotation of oversized plain-text logs, preserving inode; record JSONL files untouched.
- Voice: default-off Alibaba Qwen3-ASR-Flash helper (`qwen_asr.py`; no credential = no network, fall back to WeChat transcription) and Silk v3 → WAV decoder (`python-aux/tools/silk_to_wav.js`, 24 kHz default).
- Tests: added offline tests for task tickets, audit fixes, and the Qwen ASR helper.
- Docs: README updated in English, Simplified Chinese, Japanese, and Korean.

## 0.1.0 - 2026-12-10

- Initial public release.
- Rust iLink bridge with QR binding, long-poll receiving, deduplication, daemon mode, and external responder interface.
- Python helper scripts from the original Luna deployment.
- README in English, Simplified Chinese, Japanese, and Korean.
