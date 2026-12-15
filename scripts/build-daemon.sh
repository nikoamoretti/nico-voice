#!/usr/bin/env bash
# Builds the release daemon and signs it with the persistent VoiceOSDevCert (never ad-hoc).
set -euo pipefail
cd "$(dirname "$0")/../macos-daemon"
swift build -c release
BIN="$(swift build -c release --show-bin-path)/voiceos-daemon"
if ! security find-certificate -c VoiceOSDevCert >/dev/null 2>&1; then
  echo "VoiceOSDevCert missing; run scripts/setup-dev-cert.sh" >&2; exit 1
fi
codesign --force --sign "VoiceOSDevCert" --identifier "ai.voiceos.daemon" --options runtime \
  --entitlements ../scripts/daemon.entitlements "$BIN"
codesign --verify --strict --verbose=2 "$BIN"
codesign -dv "$BIN" 2>&1 | grep -E "Identifier|Signature|Authority|flags" || true
echo "built+signed $BIN"
