import Foundation
import AVFoundation

enum Earcon: String, Sendable, CaseIterable {
    case ack, exec, done, error, confirm
}

/// Procedural earcons: sine/chime tones synthesized into PCM buffers. No audio files on disk.
/// The audio engine runs only around a beep: it starts for one and is let go `rest` seconds after the last has ended. Left
/// running it keeps the output device open and the Mac from idle sleep for as long as the daemon lives. Five seconds, so that the
/// beeps of one request share a start (55 to 80 ms on the built-in speaker; how long a Bluetooth link needs is not known).
/// Not while `mayRest` says no (a microphone is open): starting an output engine can make macOS announce a device change, which
/// the engine behind the microphone answers by re-attaching, 0.4 s deaf. Then the one engine stays, and is let go afterwards.
final class EarconPlayer: @unchecked Sendable {
    private let queue = DispatchQueue(label: "voiceos.earcon")
    private var engine: AVAudioEngine?
    private var node: AVAudioPlayerNode?
    private let sampleRate = 44100.0
    private var observer: NSObjectProtocol?
    private var sounding: (earcon: Earcon, until: Double, mayRepeat: Bool)?
    private var cache: [Earcon: AVAudioPCMBuffer] = [:]
    private(set) var lastPlayed: Earcon?
    private(set) var playCount = 0
    var awake: Bool { queue.sync { engine?.isRunning == true } }
    private let rest: Double
    private let mayRest: @Sendable () -> Bool
    // Queue ordering lets any ongoing teardown finish before mic setup starts.
    // Count overlapping starts because permission and model loads can suspend.
    private var startingMics = 0
    func beginMicSetup() { queue.sync { startingMics += 1 } }
    func endMicSetup() { queue.sync { startingMics -= 1 } }

    private var restDue = 0             // only the newest wait counts
    /// For the tests: each new engine before it starts, to silence it and choose where it plays.
    private let prepare: (@Sendable (AVAudioEngine, AVAudioPlayerNode) throws -> Void)?

    init(rest: Double = 5, mayRest: @escaping @Sendable () -> Bool = { true },
         prepare: (@Sendable (AVAudioEngine, AVAudioPlayerNode) throws -> Void)? = nil) {
        self.rest = rest; self.mayRest = mayRest; self.prepare = prepare
    }

    /// Notes: (frequency Hz, start s, duration s, gain)
    private func recipe(_ e: Earcon) -> [(Double, Double, Double, Double)] {
        switch e {
        case .ack:     return [(880, 0, 0.045, 0.25)]
        case .exec:    return [(660, 0, 0.03, 0.2), (990, 0.04, 0.03, 0.2)]
        case .done:    return [(523.25, 0, 0.09, 0.28), (659.25, 0.08, 0.09, 0.28), (783.99, 0.16, 0.22, 0.28)]
        case .error:   return [(196, 0, 0.12, 0.3), (146.83, 0.14, 0.2, 0.3)]
        case .confirm: return [(740, 0, 0.11, 0.3), (988, 0.14, 0.11, 0.3), (740, 0.32, 0.11, 0.3), (988, 0.46, 0.14, 0.3)]
        }
    }

    func buffer(for e: Earcon) -> AVAudioPCMBuffer? {
        let notes = recipe(e)
        let total = notes.map { $0.1 + $0.2 }.max() ?? 0.1
        let frames = AVAudioFrameCount((total + 0.05) * sampleRate)
        guard let fmt = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1),
              let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: frames) else { return nil }
        buf.frameLength = frames
        let ptr = buf.floatChannelData![0]
        for i in 0..<Int(frames) { ptr[i] = 0 }
        for (freq, start, dur, gain) in notes {
            let s0 = Int(start * sampleRate), n = Int(dur * sampleRate)
            for i in 0..<n where s0 + i < Int(frames) {
                let t = Double(i) / sampleRate
                let attack = min(1, t / 0.004)
                let decay = exp(-4.0 * t / dur)
                let v = sin(2 * .pi * freq * t) + 0.3 * sin(4 * .pi * freq * t)
                ptr[s0 + i] += Float(v * attack * decay * gain)
            }
        }
        return buf
    }

    func play(_ e: Earcon) {
        queue.async { [self] in
            lastPlayed = e; playCount += 1
            sound(e, mayRepeat: true)
        }
    }

    // MARK: engine (queue only)

    private func sound(_ e: Earcon, mayRepeat: Bool) {
        if cache[e] == nil { cache[e] = buffer(for: e) }
        guard let b = cache[e] else { return }
        do {
            // Not only the first time: macOS stops an engine whose output device changes, and on a stopped one every beep is silent.
            if engine?.isRunning != true { letGo(); try start() }
        } catch {
            log("earcon \(e.rawValue) \(mayRepeat ? "tried again" : "skipped"): \(error.localizedDescription)")
            letGo()
            if mayRepeat { sound(e, mayRepeat: false) }
            return
        }
        guard let n = node else { return }
        if !n.isPlaying { n.play() }
        n.scheduleBuffer(b, at: nil, options: .interrupts, completionHandler: nil)
        let length = Double(b.frameLength) / sampleRate
        sounding = (e, nowMs() + length * 1000, mayRepeat)
        restAfter(length + rest)
    }

    private func restAfter(_ seconds: Double) {
        restDue += 1
        let due = restDue
        queue.asyncAfter(deadline: .now() + seconds) { [weak self] in
            guard let self, restDue == due else { return }      // a later beep brought its own
            if startingMics == 0 && mayRest() { letGo() } else { restAfter(rest) }
        }
    }

    private func start() throws {
        let eng = AVAudioEngine(), n = AVAudioPlayerNode(), id = ObjectIdentifier(eng)
        eng.attach(n)
        try prepare?(eng, n)
        let fmt = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
        eng.connect(n, to: eng.mainMixerNode, format: fmt)
        try eng.start()
        engine = eng; node = n
        observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: eng, queue: nil) { [weak self] _ in
            guard let self else { return }
            queue.async { self.deviceChanged(id) }
        }
    }

    /// Under a beep: once more on the new device, or a question could come up without its sound. After it: the next beep starts a new engine.
    private func deviceChanged(_ id: ObjectIdentifier) {
        guard let engine, ObjectIdentifier(engine) == id, !engine.isRunning, let s = sounding, s.mayRepeat, nowMs() < s.until else { return }
        sound(s.earcon, mayRepeat: false)
    }

    private func letGo() {
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil; sounding = nil; restDue += 1
        node?.stop(); engine?.stop()
        engine = nil; node = nil
    }

    /// Duck immediately (VAD speech onset).
    func stopAll() {
        queue.async { [self] in sounding = nil; node?.stop() }
    }
}
