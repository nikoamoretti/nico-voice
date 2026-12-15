import Foundation
import AVFoundation

enum Earcon: String, Sendable, CaseIterable {
    case ack, exec, done, error, confirm
}

/// Procedural earcons: sine/chime tones synthesized into PCM buffers. No audio files on disk.
/// The audio engine starts lazily on first play, so an idle daemon never touches an output device.
final class EarconPlayer: @unchecked Sendable {
    private let queue = DispatchQueue(label: "voiceos.earcon")
    private var engine: AVAudioEngine?
    private var node: AVAudioPlayerNode?
    private let sampleRate = 44100.0
    private var cache: [Earcon: AVAudioPCMBuffer] = [:]
    private(set) var lastPlayed: Earcon?
    private(set) var playCount = 0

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
            do {
                if engine == nil {
                    let eng = AVAudioEngine(), n = AVAudioPlayerNode()
                    eng.attach(n)
                    let fmt = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
                    eng.connect(n, to: eng.mainMixerNode, format: fmt)
                    try eng.start()
                    engine = eng; node = n
                }
                if cache[e] == nil { cache[e] = buffer(for: e) }
                guard let b = cache[e], let n = node else { return }
                if !n.isPlaying { n.play() }
                n.scheduleBuffer(b, at: nil, options: .interrupts, completionHandler: nil)
            } catch {
                log("earcon \(e.rawValue) skipped: \(error.localizedDescription)")
                engine = nil; node = nil
            }
        }
    }

    /// Duck immediately (VAD speech onset).
    func stopAll() {
        queue.async { [self] in node?.stop() }
    }
}
