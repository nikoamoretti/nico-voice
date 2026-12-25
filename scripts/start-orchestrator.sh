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

# A key that was set in the shell where `voiceos` was typed (see start_orchestrator in voiceos-ctl.sh).
PIPE="$HOME/.voice-os/key.pipe"
if [ -p "$PIPE" ] && [ -O "$PIPE" ]; then
  exec 3<>"$PIPE"                    # both ways: opening it to read alone would wait for ever if nobody is writing
  if IFS= read -r -t 5 -u 3 HANDED && [ -n "$HANDED" ]; then export GEMINI_LIVE_API_KEY="$HANDED"; fi
  exec 3>&-
  rm -f "$PIPE"
fi

cd "$ROOT/orchestrator"
RUN=(uv run)
if [ -z "${GEMINI_LIVE_API_KEY:-}${GEMINI_API_KEY:-}${GOOGLE_API_KEY:-}" ] \
   && command -v key >/dev/null 2>&1 \
   && key list 2>/dev/null | grep -q '^GEMINI_LIVE_API_KEY'; then
  RUN=(key run GEMINI_LIVE_API_KEY -- uv run)
fi
exec "${RUN[@]}" voice-os run "$@"
