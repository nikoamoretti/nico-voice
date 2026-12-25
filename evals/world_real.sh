#!/bin/bash
# What reading the tree on demand changes, on the real screen and without a daemon (see world_reader.swift). Under 4 minutes.
#   evals/world_real.sh build <dir> [old revision] [new revision]     then, with the screen unlocked:    evals/world_real.sh run <dir>
set -u
cd "$(dirname "$0")/.." || exit 1
mode=$1; out=$2
if [ "$mode" = build ]; then
  for v in old:${3:-c2d4770} new:${4:-HEAD}; do
    name=${v%%:*}; rev=${v#*:}; mkdir -p "$out/$name" || exit 1
    for f in State/AXTreeBridge State/WorldStateDaemon IPC/RPC; do
      git show "$rev:macos-daemon/Sources/VoiceOSDaemon/$f.swift" > "$out/$name/$(basename $f).swift" || exit 1
    done
    # Nothing is written to anybody's app: the daemon's one attribute write is taken out, and a build that still has one is refused.
    sed -i '' 's/AXUIElementSetAttributeValue(el, "AXManualAccessibility" as CFString, kCFBooleanTrue)/AXError.success/' "$out/$name/AXTreeBridge.swift"
    ! grep -q "AXUIElementSetAttributeValue" "$out/$name"/*.swift || { echo "$name still writes to apps"; exit 1; }
    cp evals/world_reader.swift "$out/$name/main.swift"
    flag=; grep -q "func readTree" "$out/$name/WorldStateDaemon.swift" && flag="-D LAZY"
    swiftc -O -swift-version 6 $flag "$out/$name"/*.swift -o "$out/reader_$name" || exit 1
    echo "built $name from $(git rev-parse --short "$rev")"
  done
  exit 0
fi
run() {     # label, version, mode, seconds. Exit 3 (the screen was locked) and 2 (no permission) end everything.
  line=$("$out/reader_$2" "$3" "$4" 2>/dev/null); rc=$?
  echo "$1: $line"
  [ $rc = 2 ] || [ $rc = 3 ] && exit $rc
  return 0
}
echo "== idle, 20 s each, on the app in front ($(date +%H:%M))"
for i in 1 2 3; do
  order="old new"; [ $i = 2 ] && order="new old"
  for v in $order; do run "round $i $v" $v idle 20; done
done
echo "== left unread for 60 s"
run "new" new sparse 60
run "old, straight after" old count 0
