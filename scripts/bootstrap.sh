#!/usr/bin/env bash
# Installs CLI deps and downloads the small local models into ~/.voice-os/models.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
M="$HOME/.voice-os/models"
mkdir -p "$M/asr" "$HOME/.voice-os/"{snapshots,workspace,chrome-profile} "$HOME/Library/Application Support/VoiceOS"
chmod 700 "$HOME/.voice-os"

for pkg in llama.cpp ripgrep uv portaudio; do
  if brew list --formula "$pkg" >/dev/null 2>&1; then echo "ok   $pkg"; else echo "brew install $pkg"; brew install "$pkg"; fi
done

dl() { # url dest
  if [ -s "$2" ]; then echo "ok   $(basename "$2")"; return; fi
  echo "get  $(basename "$2")"
  curl -fL --retry 3 -o "$2.part" "$1" && mv "$2.part" "$2"
}

dl "https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx" "$M/silero_vad.onnx"
dl "https://huggingface.co/unsloth/Qwen3-0.6B-GGUF/resolve/main/Qwen3-0.6B-Q4_K_M.gguf" "$M/Qwen3-0.6B-Q4_K_M.gguf"
dl "https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/main/SmolLM2-135M-Instruct-Q4_K_M.gguf" "$M/SmolLM2-135M-Instruct-Q4_K_M.gguf"

if [ ! -f "$M/asr/.done" ]; then
  echo "get  streaming ASR weights"
  tmp="$(mktemp -d)"
  curl -fL --retry 3 -o "$tmp/asr.tar.bz2" "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-en-2023-06-26.tar.bz2" \
    && tar -xjf "$tmp/asr.tar.bz2" -C "$M/asr" --strip-components=1 && touch "$M/asr/.done" \
    || echo "warn: ASR weights download failed; offline ASR disabled until rerun"
  rm -rf "$tmp"
fi
# On-device speech (Parakeet TDT 0.6B v3 + Silero VAD, Core ML / Neural Engine) is fetched by the daemon itself into
# ~/Library/Application Support/FluidAudio, so first use never waits on the network. Skipped when already present.
DAEMON="$(dirname "$0")/../macos-daemon/.build/out/Products/Release/voiceos-daemon"
if [ -x "$DAEMON" ]; then
  VER="$(grep -E '^\s*model_version:' "$(dirname "$0")/../config/models.yaml" | head -1 | sed -E 's/.*"([^"]+)".*/\1/')"
  echo "get  FluidAudio models (${VER:-v3})"
  "$DAEMON" --download-models "${VER:-v3}" || echo "warn: FluidAudio download failed; run scripts/build-daemon.sh then rerun"
fi
echo "bootstrap done"; du -sh "$M"
