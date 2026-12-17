import Foundation
import AVFoundation
import CoreAudio

/// First channel of the microphone -> 16 kHz mono Int16 in fixed 40 ms chunks. One per tap: it keeps the resampler's
/// filter state and the partial chunk between buffers. With voice processing on, macOS hands over several channels
/// and only the first is the echo-cancelled voice.
final class MicFramer: @unchecked Sendable {
    static let chunkSamples = 640          // 40 ms at 16 kHz
    private let outFmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!
    private var monoFmt: AVAudioFormat?
    private var converter: AVAudioConverter?
    private var carry: [Int16] = []

    func feed(_ buf: AVAudioPCMBuffer) -> [Data] {
        let n = Int(buf.frameLength)
        guard n > 0, let src = buf.floatChannelData else { return [] }
        if monoFmt?.sampleRate != buf.format.sampleRate {
            monoFmt = AVAudioFormat(standardFormatWithSampleRate: buf.format.sampleRate, channels: 1)
            converter = monoFmt.flatMap { AVAudioConverter(from: $0, to: outFmt) }
        }
        guard let monoFmt, let converter, let mono = AVAudioPCMBuffer(pcmFormat: monoFmt, frameCapacity: buf.frameLength),
              let dst = mono.floatChannelData else { return [] }
        mono.frameLength = buf.frameLength
        let step = buf.stride              // 1 unless the channels are interleaved
        for i in 0..<n { dst[0][i] = src[0][i * step] }
        let cap = AVAudioFrameCount(Double(n) * 16000 / monoFmt.sampleRate) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: cap) else { return [] }
        var fed = false
        var err: NSError?
        converter.convert(to: out, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true; status.pointee = .haveData; return mono
        }
        guard err == nil, let ch = out.int16ChannelData else { return [] }
        carry.append(contentsOf: UnsafeBufferPointer(start: ch[0], count: Int(out.frameLength)))
        var chunks: [Data] = []
        while carry.count >= Self.chunkSamples {
            chunks.append(carry.prefix(Self.chunkSamples).withUnsafeBytes { Data($0) })
            carry.removeFirst(Self.chunkSamples)
        }
        return chunks
    }
}

/// The full-duplex conversation: one AVAudioEngine for the microphone (16 kHz out to the orchestrator) and the model's
/// 24 kHz voice. Both on the same engine with voice processing on, so the speakers are cancelled out of the microphone.
/// The mic only opens on `start()`. Engine state lives on one serial queue, so play and clear keep their order.
final class LiveAudioIO: @unchecked Sendable {
    typealias ChunkSink = @Sendable (Data) -> Void

    private let queue = DispatchQueue(label: "voiceos.live-audio", qos: .userInitiated)
    private var engine: AVAudioEngine?
    private var player: AVAudioPlayerNode?
    private var observer: NSObjectProtocol?
    private var sink: ChunkSink?
    private var wantsVoiceProcessing = true
    private var builtFor: [Double] = []
    private let state = Locked<(running: Bool, aec: Bool)>((false, false))
    private let delivering = Locked<Bool>(false)        // a chunk has come out of this start

    var isRunning: Bool { state.value.running }
    var aec: Bool { state.value.aec }

    // MARK: pure conversion, exercised by the self-test

    static let playbackFormat = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!

    static func floats(fromInt16LE data: Data) -> [Float] {
        data.withUnsafeBytes { raw in
            (0..<raw.count / 2).map { Float(Int16(littleEndian: raw.loadUnaligned(fromByteOffset: $0 * 2, as: Int16.self))) / 32768.0 }
        }
    }

    static func playbackBuffer(_ data: Data) -> AVAudioPCMBuffer? {
        let samples = floats(fromInt16LE: data)
        guard !samples.isEmpty, let buf = AVAudioPCMBuffer(pcmFormat: playbackFormat, frameCapacity: AVAudioFrameCount(samples.count)),
              let dst = buf.floatChannelData else { return nil }
        buf.frameLength = AVAudioFrameCount(samples.count)
        samples.withUnsafeBufferPointer { dst[0].update(from: $0.baseAddress!, count: samples.count) }
        return buf
    }

    // MARK: control

    /// Returns whether echo cancellation is on. `voiceProcessing: false` is for measuring what it removes.
    func start(voiceProcessing: Bool = true, sink: @escaping ChunkSink) async throws -> Bool {
        if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
            _ = await AVCaptureDevice.requestAccess(for: .audio)
        }
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            throw RPCError.denied("microphone permission not granted (System Settings > Privacy > Microphone)")
        }
        let echoCancelled = try await withCheckedThrowingContinuation { (c: CheckedContinuation<Bool, Error>) in
            queue.async { [self] in
                do {
                    teardown()
                    delivering.with { $0 = false }
                    let first = delivering
                    self.sink = { chunk in first.with { $0 = true }; sink(chunk) }
                    wantsVoiceProcessing = voiceProcessing
                    try attach()
                    c.resume(returning: aec)
                } catch { teardown(); c.resume(throwing: error) }
            }
        }
        // The engine says it has started before the microphone delivers: the voice unit restarts it once, for up to two
        // seconds. Callers take "started" to mean "listening" and tell the user to talk, so wait for the first chunk.
        let deadline = nowMs() + 4000
        while !delivering.value && isRunning && nowMs() < deadline { try? await Task.sleep(nanoseconds: 20_000_000) }
        return echoCancelled
    }

    /// Waits: when this returns the microphone is closed, so the local recogniser can take it back.
    func stop() { queue.sync { teardown() } }

    func playPCM24k(_ data: Data) {
        queue.async { [self] in
            // play() on a stopped engine raises an exception; a chunk that arrives during a device switch is dropped.
            guard let engine, engine.isRunning, let player, let buf = Self.playbackBuffer(data) else { return }
            player.scheduleBuffer(buf, at: nil, options: [], completionHandler: nil)
            if !player.isPlaying { player.play() }
        }
    }

    /// Barge-in: everything scheduled is discarded at once.
    func clearPlayback() { queue.async { [self] in player?.stop() } }

    // MARK: engine (queue only)

    static func isHeadphoneOutput() -> Bool {
        var dev = AudioDeviceID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &dev) == noErr,
              dev != kAudioObjectUnknown else { return false }
        var transport: UInt32 = 0
        size = UInt32(MemoryLayout<UInt32>.size)
        addr.mSelector = kAudioDevicePropertyTransportType
        if AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, &transport) == noErr,
           transport == kAudioDeviceTransportTypeBluetooth || transport == kAudioDeviceTransportTypeBluetoothLE {
            return true
        }
        var source: UInt32 = 0
        size = UInt32(MemoryLayout<UInt32>.size)
        addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDataSource,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        if AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, &source) == noErr,
           source == 0x6864706E { // 'hdpn' (wired headphones)
            return true
        }
        return false
    }

    private func attach() throws {
        if wantsVoiceProcessing {
            if Self.isHeadphoneOutput() {
                log("headphones/Bluetooth output detected; skipping voice processing for faster start and whisper pickup")
                try build(voiceProcessing: false)
                return
            }
            do { try build(voiceProcessing: true); return } catch {
                log("echo cancellation unavailable on this audio device (\(error.localizedDescription)); continuing without it, use headphones")
                release()
            }
        }
        try build(voiceProcessing: false)
    }

    private func build(voiceProcessing: Bool) throws {
        let engine = AVAudioEngine()
        self.engine = engine
        let input = engine.inputNode
        if voiceProcessing {
            try input.setVoiceProcessingEnabled(true)        // before any tap or start
            // Voice processing turns other apps' sound down; keep that to the minimum.
            input.voiceProcessingOtherAudioDuckingConfiguration =
                AVAudioVoiceProcessingOtherAudioDuckingConfiguration(enableAdvancedDucking: false, duckingLevel: .min)
        }
        let player = AVAudioPlayerNode()
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: Self.playbackFormat)
        let fmt = input.outputFormat(forBus: 0)
        guard fmt.sampleRate > 0, fmt.channelCount > 0 else { throw RPCError.failed("no usable microphone input") }
        if voiceProcessing {
            // Left to itself the output side does not match the voice unit and the engine fails to initialise (-10875).
            engine.connect(engine.mainMixerNode, to: engine.outputNode,
                           format: AVAudioFormat(standardFormatWithSampleRate: fmt.sampleRate, channels: 1))
        }
        let framer = MicFramer(), sink = self.sink
        input.installTap(onBus: 0, bufferSize: 1024, format: fmt) { buf, _ in
            for chunk in framer.feed(buf) { sink?(chunk) }
        }
        engine.prepare()
        try engine.start()
        self.player = player
        builtFor = Self.shape(of: engine)
        state.with { $0 = (true, voiceProcessing) }
        // AirPods connecting or a new default device: the engine stops itself. Rebuild it, or we go deaf and mute.
        observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil) { [weak self] _ in
            guard let io = self else { return }
            io.queue.asyncAfter(deadline: .now() + 0.4) { io.reattach(attempt: 1) }
        }
    }

    /// The rates and channel counts a tap and its connections were built for.
    private static func shape(of engine: AVAudioEngine) -> [Double] {
        let i = engine.inputNode.outputFormat(forBus: 0), o = engine.outputNode.outputFormat(forBus: 0)
        return [i.sampleRate, Double(i.channelCount), o.sampleRate]
    }

    private func reattach(attempt: Int) {
        guard isRunning, engine?.isRunning != true else { return }       // still running: nothing to repair
        // Voice processing announces one change just after starting; the same engine then starts again. A new one would
        // announce another, forever.
        if attempt == 1, let engine, Self.shape(of: engine) == builtFor, (try? engine.start()) != nil { return }
        release()
        do { try attach(); log("live audio re-attached after a device change") } catch {
            log("live audio re-attach failed (attempt \(attempt)): \(error)")
            release()
            if attempt < 10 { queue.asyncAfter(deadline: .now() + 2) { [weak self] in self?.reattach(attempt: attempt + 1) } }
        }
    }

    private func release() {
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil
        player?.stop()
        engine?.inputNode.removeTap(onBus: 0)
        engine?.stop()
        player = nil; engine = nil
    }

    private func teardown() {
        release()
        sink = nil
        state.with { $0 = (false, false) }
    }
}
