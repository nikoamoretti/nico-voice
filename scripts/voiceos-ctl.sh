#!/usr/bin/env bash
# Background service controller for VoiceOS / Skydive. Symlinked as ~/.local/bin/voiceos.
# Usage: voiceos [start|stop|restart|toggle|live|mode [voice|text]|status|logs|login on|login off]
set -euo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  [[ "$SOURCE" != /* ]] && SOURCE="$DIR/$SOURCE"
done
ROOT="$(cd -P "$(dirname "$SOURCE")/.." && pwd)"
HOME_DIR="$HOME/.voice-os"
SOCK="${VOICEOS_SOCKET:-$HOME/Library/Application Support/VoiceOS/daemon.sock}"
DAEMON_LABEL="ai.voiceos.daemon"
ORCH_LABEL="ai.voiceos.orchestrator"
DAEMON_PLIST="$HOME_DIR/$DAEMON_LABEL.plist"
ORCH_PLIST="$HOME_DIR/$ORCH_LABEL.plist"
LOGIN_DIR="$HOME/Library/LaunchAgents"
DAEMON_BIN="$ROOT/macos-daemon/.build/out/Products/Release/voiceos-daemon"
UID_NUM="$(id -u)"

mkdir -p "$HOME_DIR" "$(dirname "$SOCK")"
chmod 700 "$HOME_DIR" "$(dirname "$SOCK")"

rpc() {
  python3 - "$SOCK" "$1" "${2:-}" <<'PY'
import json, socket, sys
sock, method, params = sys.argv[1], sys.argv[2], (json.loads(sys.argv[3]) if sys.argv[3] else {})
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(2.0)
s.connect(sock)
s.sendall((json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n").encode())
data = b""
while not data.endswith(b"\n"):
    chunk = s.recv(4096)
    if not chunk:
        break
    data += chunk
s.close()
print(data.decode().strip())
PY
}

is_running() {
  [ -S "$SOCK" ] && rpc "system.ping" >/dev/null 2>&1
}

write_plists() {
  local target_dir="$1"
  local keep_alive="$2"
  mkdir -p "$target_dir"
  cat > "$target_dir/$DAEMON_LABEL.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$DAEMON_LABEL</string>
  <key>ProgramArguments</key><array><string>$DAEMON_BIN</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>VOICEOS_SOCKET</key><string>$SOCK</string>
    <key>VOICEOS_PERMISSIONS</key><string>$ROOT/config/permissions.yaml</string>
  </dict>
  <key>StandardOutPath</key><string>$HOME_DIR/daemon.log</string>
  <key>StandardErrorPath</key><string>$HOME_DIR/daemon.log</string>
  <key>KeepAlive</key><$keep_alive/>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Interactive</string>
</dict></plist>
PL
  cat > "$target_dir/$ORCH_LABEL.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$ORCH_LABEL</string>
  <key>ProgramArguments</key><array><string>$ROOT/scripts/start-orchestrator.sh</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>VOICEOS_SOCKET</key><string>$SOCK</string>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StandardOutPath</key><string>$HOME_DIR/orchestrator.log</string>
  <key>StandardErrorPath</key><string>$HOME_DIR/orchestrator.log</string>
  <key>KeepAlive</key><false/>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Interactive</string>
</dict></plist>
PL
  chmod 600 "$target_dir/$DAEMON_LABEL.plist" "$target_dir/$ORCH_LABEL.plist"
}

# launchd starts the orchestrator without this shell's variables. A key set here goes through a pipe only this user can open,
# read once by start-orchestrator.sh: never in the plist, a file, a log or a command line.
KEY_PIPE="$HOME_DIR/key.pipe"
KEY_WRITER=""
drop_key() {
  [ -z "$KEY_WRITER" ] || kill "$KEY_WRITER" 2>/dev/null || true
  rm -f "$KEY_PIPE"
}
start_orchestrator() {
  local k="${GEMINI_LIVE_API_KEY:-${GEMINI_API_KEY:-${GOOGLE_API_KEY:-}}}"
  rm -f "$KEY_PIPE"
  if [ -n "$k" ]; then
    mkfifo -m 600 "$KEY_PIPE"
    trap drop_key EXIT
    { printf '%s\n' "$k" > "$KEY_PIPE"; } 2>/dev/null &
    KEY_WRITER=$!
  fi
  launchctl bootstrap "gui/$UID_NUM" "$ORCH_PLIST"
}

cmd_start() {
  [ -x "$DAEMON_BIN" ] || { echo "daemon not built: run $ROOT/scripts/build-daemon.sh" >&2; exit 1; }
  if is_running; then
    # Ensure orchestrator is connected too.
    local st
    st="$(rpc "system.status" 2>/dev/null || true)"
    if echo "$st" | grep -q '"menubar_state":"disconnected"'; then
      launchctl bootout "gui/$UID_NUM/$ORCH_LABEL" 2>/dev/null || true
      write_plists "$HOME_DIR" "false"
      start_orchestrator
    else
      echo "VoiceOS is already running (look for the waveform icon in the top bar)."
      return 0
    fi
  else
    launchctl bootout "gui/$UID_NUM/$ORCH_LABEL" 2>/dev/null || true
    launchctl bootout "gui/$UID_NUM/$DAEMON_LABEL" 2>/dev/null || true
    rm -f "$SOCK"
    write_plists "$HOME_DIR" "false"
    launchctl bootstrap "gui/$UID_NUM" "$DAEMON_PLIST"
    for _ in $(seq 1 50); do [ -S "$SOCK" ] && break; sleep 0.1; done
    [ -S "$SOCK" ] || { echo "daemon failed to start; see $HOME_DIR/daemon.log" >&2; exit 1; }
    start_orchestrator
  fi

  # Wait until orchestrator subscribes and menu bar transitions out of "disconnected".
  for _ in $(seq 1 120); do
    if st="$(rpc "system.status" 2>/dev/null)"; then
      if ! echo "$st" | grep -q '"menubar_state":"disconnected"'; then
        echo "VoiceOS running (top bar icon active). Double-tap Right Option, press ⌃⌥Space, or click the icon to talk."
        return 0
      fi
    fi
    sleep 0.15
  done
  echo "VoiceOS daemon started, but orchestrator did not connect in time; see $HOME_DIR/orchestrator.log" >&2
  exit 1
}

cmd_stop() {
  launchctl bootout "gui/$UID_NUM/$ORCH_LABEL" 2>/dev/null || true
  launchctl bootout "gui/$UID_NUM/$DAEMON_LABEL" 2>/dev/null || true
  rm -f "$SOCK"
  echo "VoiceOS stopped."
}

agent_state() {
  # "running" when launchd has the agent with a live PID, "loaded" without one, "stopped" when it is not loaded
  local line
  line="$(launchctl list 2>/dev/null | awk -v l="$1" '$3 == l')"
  if [ -z "$line" ]; then echo "stopped"
  elif [ "$(echo "$line" | awk '{print $1}')" != "-" ]; then echo "running"
  else echo "loaded"; fi
}

cmd_status() {
  local agents
  agents="daemon=$(agent_state "$DAEMON_LABEL") orchestrator=$(agent_state "$ORCH_LABEL")"
  if ! is_running; then
    echo "VoiceOS: stopped | $agents"
    exit 1
  fi
  rpc "system.status" | AGENTS="$agents" python3 -c '
import json, os, sys
r = json.load(sys.stdin).get("result", {})
print("VoiceOS: {m} | {ag} | replies={rm} | live_audio={la} aec={aec} | rss={rss:.0f} MB | ax={ax} rec={rec} mic={mic}".format(
    m=r.get("menubar_state", "unknown"), ag=os.environ["AGENTS"], rm=r.get("reply_mode", "voice"),
    la=r.get("live_audio"), aec=r.get("live_aec"),
    rss=r.get("rss_mb", 0), ax=r.get("ax_trusted"), rec=r.get("screen_recording"), mic=r.get("mic"),
))
'
}

cmd_toggle() {
  if ! is_running; then
    cmd_start
  fi
  rpc "session.toggle" '{"source":"cli"}' >/dev/null
}

cmd_live() {
  if ! is_running; then
    cmd_start
  fi
  local st
  st="$(rpc "system.status")"
  if echo "$st" | grep -qE '"menubar_state":"(standby|stopped)"'; then
    rpc "session.toggle" '{"source":"cli"}' >/dev/null
    echo "Skydive live."
  else
    echo "Skydive is already live."
  fi
}

cmd_mode() {
  local want="${1:-}"
  if [ -z "$want" ]; then
    if is_running; then
      rpc "system.status" | python3 -c 'import json,sys; r=json.load(sys.stdin).get("result",{}); print("Reply mode:", r.get("reply_mode","voice"))'
    else
      python3 - "$HOME_DIR/prefs.json" <<'PY'
import json, os, sys
p = sys.argv[1]
v = True
if os.path.exists(p):
    try: v = bool(json.load(open(p)).get("voice_replies", True))
    except Exception: pass
print("Reply mode:", "voice" if v else "text")
PY
    fi
    return 0
  fi
  case "$want" in
    voice|speak|spoken|audio|on) want="voice" ;;
    text|silent|quiet|mute|muted|off) want="text" ;;
    *) echo "Usage: voiceos mode [voice|text]" >&2; exit 2 ;;
  esac
  if is_running; then
    rpc "session.set_reply_mode" "{\"mode\":\"$want\",\"source\":\"cli\"}" >/dev/null
  else
    mkdir -p "$HOME_DIR"
    python3 - "$HOME_DIR/prefs.json" "$want" <<'PY'
import json, os, sys
p, want = sys.argv[1], sys.argv[2]
d = {}
if os.path.exists(p):
    try: d = json.load(open(p))
    except Exception: d = {}
d["voice_replies"] = (want == "voice")
with open(p, "w") as f: json.dump(d, f, indent=2, sort_keys=True)
PY
  fi
  if [ "$want" = "voice" ]; then
    echo "Reply mode: voice (speaks back + HUD)"
  else
    echo "Reply mode: text (silent — writes to HUD only)"
  fi
}

cmd_login() {
  case "${1:-}" in
    on)
      write_plists "$LOGIN_DIR" "false"
      echo "Start-at-login enabled (plists installed in $LOGIN_DIR)."
      ;;
    off)
      rm -f "$LOGIN_DIR/$DAEMON_LABEL.plist" "$LOGIN_DIR/$ORCH_LABEL.plist"
      echo "Start-at-login disabled."
      ;;
    *)
      if [ -f "$LOGIN_DIR/$DAEMON_LABEL.plist" ] && [ -f "$LOGIN_DIR/$ORCH_LABEL.plist" ]; then
        echo "Start-at-login: enabled"
      else
        echo "Start-at-login: disabled (run 'voiceos login on' to enable)"
      fi
      ;;
  esac
}

case "${1:-start}" in
  start)   cmd_start ;;
  stop)    cmd_stop ;;
  restart) cmd_stop; sleep 0.3; cmd_start ;;
  toggle)  cmd_toggle ;;
  live)    cmd_live ;;
  mode)    cmd_mode "${2:-}" ;;
  status)  cmd_status ;;
  login)   cmd_login "${2:-}" ;;
  logs)    tail -n 40 -f "$HOME_DIR/activity.log" "$HOME_DIR/orchestrator.log" ;;
  *)       echo "Usage: voiceos [start|stop|restart|toggle|live|mode [voice|text]|status|logs|login on|login off]" >&2; exit 2 ;;
esac
