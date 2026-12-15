import Foundation
import AVFoundation

/// Captures the microphone as 16 kHz mono Int16 PCM in 512-sample (32 ms) frames.
/// It only starts on an explicit `audio.start`, so the mic is never opened at daemon launch.
final class AudioPipeline: @unchecked Sendable {
    typealias FrameSink = @Sendable (Data) -> Void

    private let engine = AVAudioEngine()
    private let runningBox = Locked<Bool>(false)
    private var carry: [Int16] = []
    private var sink: FrameSink?
    private var onset: (@Sendable () -> Void)?
    private var speaking = false
    private var quietFrames = 0
    static let frameSamples = 512

    var isRunning: Bool { runningBox.value }

    static func micStatus() -> String {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return "authorized"
        case .denied: return "denied"
        case .restricted: return "restricted"
        case .notDetermined: return "not_determined"
        @unknown default: return "unknown"
        }
    }

    func start(sink: @escaping FrameSink, onSpeechOnset: @escaping @Sendable () -> Void) async throws {
        if isRunning { return }
        if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
            _ = await AVCaptureDevice.requestAccess(for: .audio)
        }
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            throw RPCError.denied("microphone permission not granted (System Settings > Privacy > Microphone)")
        }
        let input = engine.inputNode
        let inFmt = input.outputFormat(forBus: 0)
        guard let outFmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true),
              let conv = AVAudioConverter(from: inFmt, to: outFmt) else {
            throw RPCError.failed("cannot build 16 kHz converter from \(inFmt)")
        }
        self.sink = sink
        self.onset = onSpeechOnset
        input.installTap(onBus: 0, bufferSize: 2048, format: inFmt) { [weak self] buf, _ in
            self?.handle(buf, conv, outFmt)
        }
        engine.prepare()
        try engine.start()
        runningBox.with { $0 = true }
    }

    func stop() {
        let was = runningBox.with { r -> Bool in let w = r; r = false; return w }
        guard was else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        carry.removeAll()
    }

    /// Start again with the same listeners, after something else has had the microphone.
    func restart() async throws {
        if let sink, let onset { try await start(sink: sink, onSpeechOnset: onset) }
    }

    private func handle(_ buf: AVAudioPCMBuffer, _ conv: AVAudioConverter, _ outFmt: AVAudioFormat) {
        let ratio = outFmt.sampleRate / buf.format.sampleRate
        let cap = AVAudioFrameCount(Double(buf.frameLength) * ratio) + 32
        guard let out = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: cap) else { return }
        var fed = false
        var err: NSError?
        conv.convert(to: out, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true; status.pointee = .haveData; return buf
        }
        guard err == nil, let ch = out.int16ChannelData else { return }
        carry.append(contentsOf: UnsafeBufferPointer(start: ch[0], count: Int(out.frameLength)))
        while carry.count >= Self.frameSamples {
            let frame = Array(carry.prefix(Self.frameSamples))
            carry.removeFirst(Self.frameSamples)
            detectOnset(frame)
            frame.withUnsafeBytes { sink?(Data($0)) }
        }
    }

    /// Cheap RMS gate used only to duck TTS/earcons instantly; the real VAD runs in the orchestrator.
    private func detectOnset(_ f: [Int16]) {
        var acc = 0.0
        for s in f { acc += Double(s) * Double(s) }
        let rms = (acc / Double(f.count)).squareRoot() / 32768.0
        if rms > 0.02 {
            quietFrames = 0
            if !speaking { speaking = true; onset?() }
        } else {
            quietFrames += 1
            if quietFrames > 20 { speaking = false }
        }
    }
}

/// `say` based TTS, used only for disambiguation and Tier-2 confirmations. Ducks on speech onset.
final class Speaker: @unchecked Sendable {
    private let proc = Locked<Process?>(nil)
    private let children: ChildRegistry
    init(children: ChildRegistry) { self.children = children }

    func say(_ text: String) {
        stop()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/say")
        p.arguments = ["-r", "210", String(text.prefix(300))]
        do {
            try p.run()
            children.add(p)
            proc.with { $0 = p }
        } catch { log("say failed: \(error)") }
    }

    func stop() {
        proc.with { p in
            if let p, p.isRunning { p.terminate() }
            p = nil
        }
    }
}
