#!/usr/bin/env bash
# Starts everything voice-os needs, in order, and tears it all down on exit:
#   1. the signed Swift daemon (as a LaunchAgent, so macOS permissions belong to the daemon itself)
#   2. only with --local-only or --text: llama-server with the Tier-1 model on 127.0.0.1:8089 (and, with
#      VOICEOS_EOU_LLM=1, a semantic end-of-utterance model on :8090)
#   3. the Python orchestrator
# Usage:  scripts/run.sh [--autostart | --text | --local-only] [--check]
#   (no flag)     Skydive: no microphone until you double-tap Right Option (or Control-Option-Space), then talk to Gemini
#   --autostart   the same, already in a conversation
#   --local-only  100 % offline: on-device ASR + Tier 0/1, always listening. No live tier, no API key read or needed.
#   --text        type commands instead of speaking (no microphone needed)
#   --check       start services, verify them, print a status table, stop. Exit code 0 = healthy. Opens the conversation
#                 microphone for a moment to prove it can, then closes it; nothing is sent anywhere.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR="$HOME/.voice-os"
SOCK="${VOICEOS_SOCKET:-$HOME/Library/Application Support/VoiceOS/daemon.sock}"
LABEL="ai.voiceos.daemon"
PLIST="$HOME_DIR/$LABEL.plist"
LOG="$HOME_DIR/daemon.log"
MODELS="$HOME_DIR/models"
T1_MODEL="${VOICEOS_T1_MODEL:-$MODELS/Qwen3-0.6B-Q4_K_M.gguf}"
EOU_MODEL="$MODELS/SmolLM2-135M-Instruct-Q4_K_M.gguf"
mkdir -p "$HOME_DIR" "$(dirname "$SOCK")"
chmod 700 "$HOME_DIR" "$(dirname "$SOCK")"

TEXT=0; CHECK=0; LOCAL=0; AUTO=0
for a in "$@"; do case "$a" in --text) TEXT=1;; --check) CHECK=1;; --local-only) LOCAL=1;; --autostart) AUTO=1;; *) echo "unknown flag $a" >&2; exit 2;; esac; done
if [ "$AUTO" = "1" ] && [ $((LOCAL + TEXT + CHECK)) -gt 0 ]; then echo "--autostart starts a Skydive conversation: not with --local-only, --text or --check" >&2; exit 2; fi
# Gemini Live does the work in Skydive mode: the local model (about 1 GB) is only for the other loops. The config or
# VOICEOS_OFFLINE can choose the on-device loop without any flag.
LLM=$((LOCAL + TEXT))
if [ "${VOICEOS_OFFLINE:-0}" = "1" ] || grep -Eqs '^[[:space:]]*(offline_only:[[:space:]]*true|enable_live_tier:[[:space:]]*false)' "$ROOT/config/permissions.yaml"; then
  LLM=$((LLM + 1))
fi
# -- flags read --

DAEMON_BIN="$(ls "$ROOT"/macos-daemon/.build/out/Products/Release/voiceos-daemon 2>/dev/null || true)"
if [ -z "$DAEMON_BIN" ]; then echo "daemon not built: run scripts/build-daemon.sh" >&2; exit 1; fi
if [ "$LLM" -gt 0 ]; then
  [ -f "$T1_MODEL" ] || { echo "Tier-1 model missing: run scripts/bootstrap.sh" >&2; exit 1; }
  command -v llama-server >/dev/null || { echo "llama-server missing: run scripts/bootstrap.sh" >&2; exit 1; }
fi
command -v uv >/dev/null || { echo "uv missing: run scripts/bootstrap.sh" >&2; exit 1; }

PIDS=()
cleanup() {
  trap - EXIT INT TERM
  echo; echo "[run] stopping services"
  for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null || true; done
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  for p in "${PIDS[@]:-}"; do [ -n "$p" ] && wait "$p" 2>/dev/null || true; done
}
trap cleanup EXIT INT TERM

# --- 1. daemon (LaunchAgent) ---------------------------------------------------------------------
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$SOCK"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$DAEMON_BIN</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>VOICEOS_SOCKET</key><string>$SOCK</string>
    <key>VOICEOS_PERMISSIONS</key><string>$ROOT/config/permissions.yaml</string>
  </dict>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
  <key>KeepAlive</key><false/><key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Interactive</string>
</dict></plist>
PL
chmod 600 "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
for _ in $(seq 1 50); do [ -S "$SOCK" ] && break; sleep 0.1; done
[ -S "$SOCK" ] || { echo "daemon did not create its socket; see $LOG" >&2; exit 1; }
echo "[run] daemon up   $(stat -f '%Sp' "$SOCK") $SOCK"

# --- 2. Tier-1 llama-server ------------------------------------------------------------------------
NGL=99
if pmset -g batt | grep -q "Battery Power"; then
  PCT="$(pmset -g batt | grep -Eo '[0-9]+%' | head -1 | tr -d %)"
  if [ "${PCT:-100}" -lt 10 ]; then NGL=0; echo "[run] on battery at ${PCT}%: Tier-1 on CPU, Metal bypassed"; fi
fi
if [ "$LLM" = "0" ]; then
  :
elif grep -Eq '^\s*enable_local_llm:\s*false' "$ROOT/config/models.yaml"; then
  echo "[run] tier-1 off (enable_local_llm: false): Tier 0 + phonetic aliases only"
elif curl -sf --max-time 1 http://127.0.0.1:8089/health >/dev/null 2>&1; then
  echo "[run] llama-server already running on :8089 (reusing)"
else
  llama-server -m "$T1_MODEL" --host 127.0.0.1 --port 8089 -c 2048 -ngl "$NGL" -np 1 --jinja --cache-reuse 128 -fa on \
    >"$HOME_DIR/llama-tier1.log" 2>&1 &
  PIDS+=("$!")
  for _ in $(seq 1 150); do curl -sf --max-time 1 http://127.0.0.1:8089/health >/dev/null 2>&1 && break; sleep 0.2; done
  curl -sf --max-time 1 http://127.0.0.1:8089/health >/dev/null || { echo "llama-server failed; see $HOME_DIR/llama-tier1.log" >&2; exit 1; }
  echo "[run] tier-1 up   Qwen3-0.6B Q4_K_M on 127.0.0.1:8089 (ngl=$NGL)"
fi

# --- 3. optional semantic EOU model ------------------------------------------------------------------
if [ "$LLM" -gt 0 ] && [ "${VOICEOS_EOU_LLM:-0}" = "1" ] && [ -f "$EOU_MODEL" ]; then
  llama-server -m "$EOU_MODEL" --host 127.0.0.1 --port 8090 -c 512 -ngl "$NGL" -np 1 >"$HOME_DIR/llama-eou.log" 2>&1 &
  PIDS+=("$!")
  echo "[run] eou llm up  SmolLM2-135M on 127.0.0.1:8090"
fi

# --- 4. orchestrator --------------------------------------------------------------------------------
export VOICEOS_SOCKET="$SOCK"
cd "$ROOT/orchestrator"
# The live tier needs GEMINI_API_KEY (or GOOGLE_API_KEY) in the environment; fetch it with `key` only when it is not already set.
RUN=(uv run)
if [ "$LOCAL" = "1" ]; then
  export VOICEOS_OFFLINE=1 VOICEOS_LOCAL_ONLY=1
  RUN=(env -u GEMINI_LIVE_API_KEY -u GEMINI_API_KEY -u GOOGLE_API_KEY -u ANTHROPIC_API_KEY -u DEEPGRAM_API_KEY -u OPENAI_API_KEY uv run)
  echo "[run] local-only: no network tiers, no API keys"
elif [ -z "${GEMINI_LIVE_API_KEY:-}${GEMINI_API_KEY:-}${GOOGLE_API_KEY:-}" ] && command -v key >/dev/null 2>&1 && key list 2>/dev/null | grep -q '^GEMINI_LIVE_API_KEY'; then
  RUN=(key run GEMINI_LIVE_API_KEY -- uv run)
fi
if [ "$CHECK" = "1" ]; then
  "${RUN[@]}" voice-os check
  echo "[run] say: battery"; "${RUN[@]}" voice-os say battery
  echo "[run] say: open crumb (dry: phonetic route only prints the plan)"; "${RUN[@]}" python -c "
from voice_os.config import load_config; from voice_os.brain.tier0_aliases import Tier0
m=Tier0(load_config().aliases).match('open crumb'); print('  ->', m.alias_id, m.slots)"
  echo "[run] health check passed"
  exit 0
fi
FLAGS=()
[ "$TEXT" = "1" ] && FLAGS+=(--text)
[ "$AUTO" = "1" ] && FLAGS+=(--autostart)
"${RUN[@]}" voice-os run ${FLAGS[@]+"${FLAGS[@]}"}
