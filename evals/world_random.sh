#!/bin/bash
# Old against new `WorldStateDaemon` on made-up apps (world_random.swift); exit 1 if the new one handed out an out-of-date tree.
#   evals/world_random.sh <dir> [sequences] [break-age | break-notice]      (the last breaks the new one, to see the check fail)
set -u
cd "$(dirname "$0")/.." || exit 1
out=$1; n=${2:-3000}; broken=${3:-}
D=macos-daemon/Sources/VoiceOSDaemon
mkdir -p "$out" || exit 1
git show "c2d4770:$D/State/WorldStateDaemon.swift" |
  sed -e 's/WorldStateDaemon/OldDaemon/g; s/WorldState/OldState/g; s/BatteryState/OldBattery/g; s/private let state/let state/; s/private func axNotification/func axNotification/' > "$out/old.swift" || exit 1
case $broken in
  break-age)    edit='s/ \&\& nowMs() - s.treeTs <= Self.shortAgeMs//' ;;               # a kept tree of any age
  break-notice) edit='s/\$0\.changes += 1 }/_ = $0 }/' ;;                              # notifications no longer mark the tree
  *)            edit='' ;;
esac
sed -e "$edit" "$D/State/WorldStateDaemon.swift" > "$out/new.swift" || exit 1
cp "$D/IPC/RPC.swift" "$out/rpc.swift"; cp evals/world_random.swift "$out/main.swift"
swiftc -O -swift-version 6 "$out"/{main,new,old,rpc}.swift -o "$out/random" || exit 1
"$out/random" "$n" 2>/dev/null
