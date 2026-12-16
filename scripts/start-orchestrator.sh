#!/usr/bin/env bash
# Launched by the ai.voiceos.orchestrator LaunchAgent. Runs the Skydive orchestrator with full PATH so `key` and `uv` resolve.
set -euo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SOCK="${VOICEOS_SOCKET:-$HOME/Library/Application Support/VoiceOS/daemon.sock}"
export VOICEOS_SOCKET="$SOCK"

# Wait briefly for the signed daemon socket (helpful at macOS login when both agents load together).
for _ in $(seq 1 100); do
  [ -S "$SOCK" ] && break
  sleep 0.1
done
[ -S "$SOCK" ] || { echo "[orchestrator] daemon socket missing at $SOCK" >&2; exit 1; }

cd "$ROOT/orchestrator"
RUN=(uv run)
if [ -z "${GEMINI_LIVE_API_KEY:-}${GEMINI_API_KEY:-}${GOOGLE_API_KEY:-}" ] \
   && command -v key >/dev/null 2>&1 \
   && key list 2>/dev/null | grep -q '^GEMINI_LIVE_API_KEY'; then
  RUN=(key run GEMINI_LIVE_API_KEY -- uv run)
fi
exec "${RUN[@]}" voice-os run "$@"
