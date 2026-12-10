#!/usr/bin/env bash
# Daemon end-to-end test (offline, no real WeChat account).
#
# Spins up tests/fake_ilink.py (a fake iLink server on 127.0.0.1:8765),
# runs `serve --daemon --max-polls 3` against it with a fake session,
# then asserts the full loop:
#   poll returns a message -> inbox.jsonl -> responder called ->
#   reply sent with the inbound context_token -> replied.jsonl ->
#   cursor saved; the same message re-delivered on the next poll is
#   deduped (no second send); a stranger's message on the same poll
#   is logged to the inbox but gets no reply (bound-sender gate);
#   typing indicator (getConfig+sendTyping) fires; notifyStart/
#   notifyStop fire.
#
# Usage: ./tests/e2e_daemon.sh [path-to-binary]
# Exit 0 = all assertions pass. Leaves nothing behind (work dir is
# a mktemp dir; the fake server is killed on exit).
set -u
BIN="${1:-./target/debug/wechat-bridge-rs}"
WORK="$(mktemp -d /tmp/wb-e2e-XXXXXX)"
trap 'kill $SERVER_PID 2>/dev/null; rm -rf "$WORK"' EXIT

mkdir -p "$WORK/state"
cat > "$WORK/state/session.json" <<'EOF'
{"bot_token":"fake-token-for-daemon-test","ilink_bot_id":"fakebot@im.bot","baseurl":"http://127.0.0.1:8765","ilink_user_id":"tester@im.wechat","x_wechat_uin_b64":"MTIz","get_updates_buf":""}
EOF
chmod 600 "$WORK/state/session.json"
cp tests/fake_ilink.py tests/responder.sh "$WORK/"
chmod +x "$WORK/responder.sh"

(cd "$WORK" && exec python3 fake_ilink.py > fake_server.log 2>&1 & echo $! > "$WORK/server.pid")
SERVER_PID="$(cat "$WORK/server.pid")"
# Wait up to 5 s for the server to listen (python startup is not instant).
for _ in 1 2 3 4 5 6 7 8 9 10; do
    if python3 -c "import socket; socket.create_connection(('127.0.0.1',8765), timeout=2).close()" 2>/dev/null; then
        break
    fi
    sleep 0.5
done
python3 -c "import socket; socket.create_connection(('127.0.0.1',8765), timeout=2).close()" \
    || { echo "FAIL: fake server did not start"; cat "$WORK/fake_server.log" 2>/dev/null; exit 1; }

WECHAT_BRIDGE_DIR="$WORK" "$BIN" serve --daemon \
    --responder "$WORK/responder.sh" --max-polls 3 > "$WORK/daemon.log" 2>&1
DAEMON_EXIT=$?

FAIL=0
check() { # check <name> <condition...>
    local name="$1"; shift
    if "$@" > /dev/null 2>&1; then echo "ok   - $name"; else echo "FAIL - $name"; FAIL=1; fi
}
check "daemon exit 0" test "$DAEMON_EXIT" -eq 0
check "inbox has 1 message" test "$(grep -c '你好，Rust 测试' "$WORK/inbox.jsonl" 2>/dev/null)" -eq 1
check "exactly 1 send" test "$(wc -l < "$WORK/sends.log" 2>/dev/null | tr -d ' ')" -eq 1
check "send went to the sender" grep -q 'tester@im.wechat' "$WORK/sends.log"
check "send carried the inbound context_token" grep -q 'CTX-TEST' "$WORK/sends.log"
check "send carried the responder reply" grep -q 'Rust 常驻模式的自动回复' "$WORK/sends.log"
check "replied.jsonl recorded message 12345" grep -q '"message_id":12345' "$WORK/replied.jsonl"
check "cursor saved" grep -q 'BUF-TEST-1' "$WORK/state/session.json"
check "typing indicator fired (sendtyping x2)" test "$(grep -c 'sendtyping' "$WORK/requests.log")" -eq 2
check "getconfig called once" test "$(grep -c 'getconfig' "$WORK/requests.log")" -eq 1
check "notify start+stop" test "$(grep -c 'notify' "$WORK/requests.log")" -eq 2
check "stranger message logged to inbox" grep -q '陌生人消息' "$WORK/inbox.jsonl"
check "stranger message got no reply" test "$(grep -c 'stranger@im.wechat' "$WORK/sends.log" 2>/dev/null)" -eq 0
check "daemon logged the bound-sender refusal" grep -q 'not from the bound sender' "$WORK/daemon.log"
check "no leftover send-progress state" test ! -e "$WORK/state/send_progress.json"

if [ "$FAIL" -eq 0 ]; then echo "E2E DAEMON: ALL PASS"; else echo "E2E DAEMON: FAILURES (logs in $WORK — kept on failure)"; trap - EXIT; fi
exit "$FAIL"
