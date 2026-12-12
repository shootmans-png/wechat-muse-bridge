#!/usr/bin/env bash
# Send-IPC end-to-end test (offline, no real WeChat account).
#
# Fake iLink on 127.0.0.1:8766 (getUpdates: empty after 0.5 s;
# sendMessage: recorded). `serve` runs against it; the Python
# bridge_common.run_rust_send must then:
#   1. send via state/send.sock (transport=ipc) reusing serve's pool;
#   2. be refused by serve's bound-sender gate for a stranger
#      (transport=ipc, FAIL, nothing reaches the fake server);
#   3. after serve stops (stale socket), fall back to the one-shot
#      `send` subprocess (transport=subprocess) and still deliver.
# Socket file must be 0600. Leaves nothing behind (mktemp work dir).
#
# Usage: ./tests/e2e_send_ipc.sh [path-to-binary]
set -u
BIN="${1:-./target/debug/wechat-bridge-rs}"
BIN="$(cd "$(dirname "$BIN")" && pwd)/$(basename "$BIN")"
BRIDGE_PY="${BRIDGE_PY:-$HOME/workspace/wechat-bridge}"
WORK="$(mktemp -d /tmp/wb-ipc-XXXXXX)"
SERVE_PID=""
SERVER_PID=""
trap 'kill $SERVE_PID $SERVER_PID 2>/dev/null; rm -rf "$WORK"' EXIT

mkdir -p "$WORK/state"
cat > "$WORK/state/session.json" <<'EOF'
{"bot_token":"fake-token-for-ipc-test","ilink_bot_id":"fakebot@im.bot","baseurl":"http://127.0.0.1:8766","ilink_user_id":"tester@im.wechat","x_wechat_uin_b64":"MTIz","get_updates_buf":""}
EOF
chmod 600 "$WORK/state/session.json"

cat > "$WORK/fake_ilink.py" <<'EOF'
import json, os, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HERE = os.path.dirname(os.path.abspath(__file__))
class H(BaseHTTPRequestHandler):
    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try: body = json.loads(raw.decode()) if raw else {}
        except ValueError: body = {}
        if self.path.endswith("/ilink/bot/getupdates"):
            time.sleep(0.5)
            self._json({"ret": 0, "get_updates_buf": "BUF-IPC", "msgs": []})
        elif self.path.endswith("/ilink/bot/sendmessage"):
            with open(os.path.join(HERE, "sends.log"), "a") as f:
                f.write(json.dumps(body, ensure_ascii=False) + "\n")
            self._json({"message_id": 1000})
        else:
            self._json({"ret": 0})
    def log_message(self, *a): pass
ThreadingHTTPServer(("127.0.0.1", 8766), H).serve_forever()
EOF
(cd "$WORK" && exec python3 fake_ilink.py > fake_server.log 2>&1 & echo $! > "$WORK/server.pid")
SERVER_PID="$(cat "$WORK/server.pid")"
for _ in 1 2 3 4 5 6 7 8 9 10; do
    python3 -c "import socket; socket.create_connection(('127.0.0.1',8766), timeout=2).close()" 2>/dev/null && break
    sleep 0.5
done

WECHAT_BRIDGE_DIR="$WORK" "$BIN" serve --max-polls 1000 \
    > "$WORK/serve.log" 2>&1 &
SERVE_PID=$!
for _ in $(seq 1 20); do [ -S "$WORK/state/send.sock" ] && break; sleep 0.5; done

send_py() { # $1=to $2=text -> prints "rc transport"
    WECHAT_BRIDGE_BASE="$WORK" WECHAT_BRIDGE_RS_BIN="$BIN" \
    BRIDGE_PY="$BRIDGE_PY" python3 - "$1" "$2" <<'EOF'
import os, sys
sys.path.insert(0, os.environ["BRIDGE_PY"])
import bridge_common
res = bridge_common.run_rust_send(sys.argv[1], sys.argv[2],
                                  "CTX-IPC", "reply:42:deadbeef")
print(res.returncode, res.transport)
EOF
}

FAIL=0
check() { local name="$1"; shift
    if "$@" > /dev/null 2>&1; then echo "ok   - $name";
    else echo "FAIL - $name"; FAIL=1; fi; }

check "send.sock exists" test -S "$WORK/state/send.sock"
check "send.sock is 0600" test "$(stat -c %a "$WORK/state/send.sock" 2>/dev/null)" = "600"

OUT="$(send_py tester@im.wechat 'ipc hello')"
check "bound send via ipc ok" test "$OUT" = "0 ipc"
check "fake server got 1 send" test "$(wc -l < "$WORK/sends.log" 2>/dev/null | tr -d ' ')" = "1"
check "send carried text+ctx" grep -q 'ipc hello' "$WORK/sends.log"
check "send carried context_token" grep -q 'CTX-IPC' "$WORK/sends.log"

OUT="$(send_py stranger@im.wechat 'must not send')"
check "stranger refused via ipc" test "$OUT" = "1 ipc"
check "stranger send never reached server" \
    test "$(wc -l < "$WORK/sends.log" | tr -d ' ')" = "1"
check "serve logged bound refusal" grep -q 'not the bound sender' "$WORK/serve.log"

kill -INT "$SERVE_PID" 2>/dev/null
for _ in $(seq 1 20); do kill -0 "$SERVE_PID" 2>/dev/null || break; sleep 0.5; done
kill -9 "$SERVE_PID" 2>/dev/null; SERVE_PID=""

OUT="$(send_py tester@im.wechat 'fallback hello')"
check "stale socket falls back to subprocess" test "$OUT" = "0 subprocess"
check "fallback send reached server" \
    test "$(wc -l < "$WORK/sends.log" | tr -d ' ')" = "2"

if [ "$FAIL" -eq 0 ]; then echo "E2E SEND IPC: ALL PASS";
else echo "E2E SEND IPC: FAILURES (logs in $WORK — kept)"; trap - EXIT; fi
exit "$FAIL"
