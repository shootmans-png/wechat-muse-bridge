#!/bin/sh
# Test responder for the daemon E2E test: reads the JSON on stdin,
# prints one fixed reply on stdout.
cat > /dev/null
printf '收到，你的测试消息我收到了，这是 Rust 常驻模式的自动回复。'
