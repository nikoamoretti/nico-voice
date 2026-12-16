#!/usr/bin/env bash
# Installs:
#   1. ~/Applications/VoiceOS.app  (launch from Spotlight, Raycast or Dock; starts service or toggles Skydive live)
#   2. ~/.local/bin/voiceos        (short CLI: voiceos start|stop|live|toggle|status|logs|login on|off)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$HOME/Applications/VoiceOS.app"
BIN_LINK="$HOME/.local/bin/voiceos"

chmod +x "$ROOT/scripts/start-orchestrator.sh" "$ROOT/scripts/voiceos-ctl.sh"
mkdir -p "$HOME/Applications" "$HOME/.local/bin"
ln -sf "$ROOT/scripts/voiceos-ctl.sh" "$BIN_LINK"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>VoiceOS</string>
  <key>CFBundleDisplayName</key><string>VoiceOS</string>
  <key>CFBundleIdentifier</key><string>ai.voiceos.launcher</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleExecutable</key><string>VoiceOS</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSMinimumSystemVersion</key><string>15.0</string>
  <key>LSUIElement</key><true/>
</dict></plist>
PLIST

cat > "$APP/Contents/MacOS/VoiceOS" <<LAUNCHER
#!/usr/bin/env bash
set -euo pipefail
export PATH="\$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
CTL="$ROOT/scripts/voiceos-ctl.sh"
if "\$CTL" status >/dev/null 2>&1; then
  exec "\$CTL" toggle >/dev/null 2>&1
else
  exec "\$CTL" start >/dev/null 2>&1
fi
LAUNCHER
chmod +x "$APP/Contents/MacOS/VoiceOS"

# Generate a clean native waveform AppIcon.icns using AppKit + iconutil.
TMP_ICON="$(mktemp -d)"
trap 'rm -rf "$TMP_ICON"' EXIT
ICONSET="$TMP_ICON/AppIcon.iconset"
mkdir -p "$ICONSET"
swift - "$ICONSET" <<'SWIFT'
import AppKit
let dir = CommandLine.arguments[1]
let sizes: [(Int, String)] = [
    (16, "icon_16x16.png"), (32, "icon_16x16@2x.png"),
    (32, "icon_32x32.png"), (64, "icon_32x32@2x.png"),
    (128, "icon_128x128.png"), (256, "icon_128x128@2x.png"),
    (256, "icon_256x256.png"), (512, "icon_256x256@2x.png"),
    (512, "icon_512x512.png"), (1024, "icon_512x512@2x.png"),
]
for (px, name) in sizes {
    let s = CGFloat(px)
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8, samplesPerPixel: 4,
                               hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    let rect = NSRect(x: 0, y: 0, width: s, height: s)
    let pad = s * 0.08
    let box = rect.insetBy(dx: pad, dy: pad)
    let path = NSBezierPath(roundedRect: box, xRadius: s * 0.22, yRadius: s * 0.22)
    let grad = NSGradient(starting: NSColor(calibratedRed: 0.42, green: 0.24, blue: 0.92, alpha: 1),
                          ending: NSColor(calibratedRed: 0.14, green: 0.11, blue: 0.34, alpha: 1))!
    grad.draw(in: path, angle: -65)
    // Five symmetric waveform bars
    let heights: [CGFloat] = [0.22, 0.42, 0.62, 0.42, 0.22]
    let barW = box.width * 0.095
    let gap = box.width * 0.065
    let totalW = CGFloat(heights.count) * barW + CGFloat(heights.count - 1) * gap
    let startX = box.midX - totalW / 2
    NSColor.white.setFill()
    for (i, h) in heights.enumerated() {
        let bh = box.height * h
        let bx = startX + CGFloat(i) * (barW + gap)
        let by = box.midY - bh / 2
        NSBezierPath(roundedRect: NSRect(x: bx, y: by, width: barW, height: bh), xRadius: barW / 2, yRadius: barW / 2).fill()
    }
    NSGraphicsContext.restoreGraphicsState()
    try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: "\(dir)/\(name)"))
}
SWIFT
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"

# Refresh LaunchServices so Spotlight sees VoiceOS.app immediately.
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" >/dev/null 2>&1 || true

echo "Installed:"
echo "  App: $APP  (launch from Spotlight / Dock)"
echo "  CLI: $BIN_LINK"
