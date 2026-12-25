// What the earcons cost when nothing sounds, and whether a beep is whole after a rest. Makes NO sound: the gain is 0 twice, and it
// plays only to the built-in speaker (never the default output, never a Bluetooth one). About a minute:
//   swiftc -O -parse-as-library -o /tmp/earcon_rest evals/earcon_rest.swift macos-daemon/Sources/VoiceOSDaemon/Audio/EarconPlayer.swift && /tmp/earcon_rest
// "left on" is a player that never rests, which is what the daemon did before 25 Dec 2026.
import AVFoundation
import CoreAudio

func log(_ s: String) { print("log: \(s)") }
func nowMs() -> Double { AVAudioTime.seconds(forHostTime: mach_absolute_time()) * 1000 }

func builtInSpeaker() -> AudioDeviceID? {
    var a = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDevices, mScope: kAudioObjectPropertyScopeGlobal, mElement: 0), n: UInt32 = 0
    let system = AudioObjectID(kAudioObjectSystemObject)
    AudioObjectGetPropertyDataSize(system, &a, 0, nil, &n)
    var ids = [AudioDeviceID](repeating: 0, count: Int(n) / 4)
    AudioObjectGetPropertyData(system, &a, 0, nil, &n, &ids)
    return ids.first { d in
        var out = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyStreams, mScope: kAudioDevicePropertyScopeOutput, mElement: 0), z: UInt32 = 0
        AudioObjectGetPropertyDataSize(d, &out, 0, nil, &z)
        var kind = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyTransportType, mScope: kAudioObjectPropertyScopeGlobal, mElement: 0)
        var t: UInt32 = 0, s: UInt32 = 4
        AudioObjectGetPropertyData(d, &kind, 0, nil, &s, &t)
        return z > 0 && t == kAudioDeviceTransportTypeBuiltIn
    }
}

func shell(_ c: String) -> String {
    let p = Process(), o = Pipe()
    p.executableURL = URL(fileURLWithPath: "/bin/sh"); p.arguments = ["-c", c]; p.standardOutput = o
    try! p.run()
    let d = o.fileHandleForReading.readDataToEndOfFile(); p.waitUntilExit()
    return String(decoding: d, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
}
func ownCPU() -> Double {
    var r = rusage(); getrusage(RUSAGE_SELF, &r)
    return Double(r.ru_utime.tv_sec + r.ru_stime.tv_sec) * 1000 + Double(r.ru_utime.tv_usec + r.ru_stime.tv_usec) / 1000
}
func coreaudiodCPU() -> Double { Double(shell("ps -axo time,comm | awk '/coreaudiod$/{split($1,a,\":\"); print (a[1]*60+a[2])*1000}'")) ?? 0 }

/// What came out of the player before the gain of 0, and what came past it.
final class Heard: @unchecked Sendable {
    private let lock = NSLock()
    private var samples: [Float] = [], firstAt = 0.0, leaked: Float = 0, engines = 0, waited = 0.0
    func reset() { lock.withLock { samples = []; firstAt = 0; waited = 0 } }
    func started(waited ms: Double) { lock.withLock { engines += 1; waited = ms } }
    func player(_ b: AVAudioPCMBuffer, _ t: AVAudioTime) {
        let s = Array(UnsafeBufferPointer(start: b.floatChannelData![0], count: Int(b.frameLength)))
        lock.withLock {
            if firstAt == 0, let i = s.firstIndex(where: { $0 != 0 }) { firstAt = AVAudioTime.seconds(forHostTime: t.hostTime) * 1000 + Double(i) / 44.1 }
            samples += s
        }
    }
    func speaker(_ b: AVAudioPCMBuffer) { lock.withLock { for i in 0..<Int(b.frameLength) { leaked = max(leaked, abs(b.floatChannelData![0][i])) } } }
    /// `firstAt` without the wait that only this test needs.
    var state: (samples: [Float], firstAt: Double, leaked: Float, engines: Int) { lock.withLock { (samples, firstAt - waited, leaked, engines) } }
}

func player(rest: Double, on dev: AudioDeviceID, _ heard: Heard) -> EarconPlayer {
    EarconPlayer(rest: rest, prepare: { e, n in
        try e.outputNode.auAudioUnit.setDeviceID(dev)
        let t = nowMs()
        Thread.sleep(forTimeInterval: 0.3)           // choosing a device announces a change, which could stop the engine under the beep
        let waited = nowMs() - t
        n.volume = 0; e.mainMixerNode.outputVolume = 0
        n.installTap(onBus: 0, bufferSize: 512, format: nil) { b, t in heard.player(b, t) }
        e.mainMixerNode.installTap(onBus: 0, bufferSize: 512, format: nil) { b, _ in heard.speaker(b) }
        heard.started(waited: waited)
    })
}

/// Plays one beep; the ms from play() to its first sample, or nil if it did not come out whole.
func beep(_ e: Earcon, _ p: EarconPlayer, _ heard: Heard) -> Double? {
    let b = p.buffer(for: e)!, all = Array(UnsafeBufferPointer(start: b.floatChannelData![0], count: Int(b.frameLength)))
    let want = Array(all[all.firstIndex { $0 != 0 }!...all.lastIndex { $0 != 0 }!])
    heard.reset()
    let t = nowMs(); p.play(e); Thread.sleep(forTimeInterval: Double(b.frameLength) / 44100 + 0.8)
    let got = heard.state
    guard got.samples.count >= want.count else { return nil }
    for s in 0...(got.samples.count - want.count) where got.samples[s] == want[0] {
        if got.samples[s..<(s + want.count)].elementsEqual(want) { return got.firstAt - t }
    }
    return nil
}

@main struct Main {
    static func main() {
        setvbuf(stdout, nil, _IONBF, 0)
        guard let dev = builtInSpeaker() else { print("no built-in speaker"); exit(3) }
        let window = 6.0, rounds = CommandLine.arguments.count > 1 ? Int(CommandLine.arguments[1])! : 2
        for _ in 0..<rounds {
            for (name, rest) in [("no beep", -1.0), ("left on", 1e6), ("rests", 0.2)] {
                let heard = Heard(), p = player(rest: rest, on: dev, heard)
                if rest > 0 { p.play(.ack) }
                Thread.sleep(forTimeInterval: 2.5)
                let audio = coreaudiodCPU(), own = ownCPU()
                Thread.sleep(forTimeInterval: window)
                let mine = ownCPU() - own, theirs = coreaudiodCPU() - audio
                let held = shell("pmset -g assertions | grep -A3 'coreaudiod.*PreventUserIdleSystemSleep' | grep -c 'Created for PID: \(getpid())'")
                print(String(format: "%@: own CPU %.2f ms/s, coreaudiod %.1f ms/s, keeps the Mac awake: %@", name, mine / window, theirs / window, held == "0" ? "no" : "yes"))
            }
        }
        for (name, rest) in [("after a rest", 0.2), ("soon after another", 1e6)] {
            let heard = Heard(), p = player(rest: rest, on: dev, heard)
            if rest > 1 { _ = beep(.ack, p, heard) }
            let ms = (0..<8).map { _ in beep(.confirm, p, heard) }, whole = ms.compactMap { $0 }.sorted()
            print("\(name): \(whole.count) of \(ms.count) whole" + (whole.isEmpty ? "" : String(format: ", first sample after median %.0f, max %.0f ms", whole[whole.count / 2], whole.last!))
                  + "; engines started \(heard.state.engines), loudest sample past the gain \(heard.state.leaked)")
        }
    }
}
