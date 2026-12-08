#!/usr/bin/env bash
# Runs the dsh-llm-pi-ai reasoning-loop / replay regression tests against the
# installed package. The sources are copied out of node_modules because Node
# refuses to strip TypeScript types for files inside node_modules.
set -euo pipefail
G=/home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-llm-pi-ai
HOIST=$(realpath "$G/../..")
HERE=$(cd "$(dirname "$0")" && pwd)
rm -rf /tmp/pi-ai-src
mkdir -p /tmp/pi-ai-src
cp -a "$G/src/." /tmp/pi-ai-src/src/
ln -s "$HOIST" /tmp/pi-ai-src/node_modules
cp "$HERE/dsh-llm-pi-ai-reasoning-loop.test.mjs" /tmp/pi-ai-src/test-guard.mjs
cd /tmp/pi-ai-src
exec node test-guard.mjs
