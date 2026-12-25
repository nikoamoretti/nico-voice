import Foundation
import AVFoundation
import CoreML
import FluidAudio

struct SpeechOptions: Sendable {
    var modelVersion = "v3"            // "v3" or "ultra": Parakeet TDT 0.6B v3 / Parakeet Ultra (config/models.yaml)
    var offline = false                // never touch the network, even to fetch a missing model
    var vadThreshold: Float = 0.6
    var minSilence: TimeInterval = 0.5 // silence before the VAD declares end of speech
    var preRollMs = 200                // audio kept from before the VAD onset
    var pttPreRollMs = 700             // covers the 300 ms hold test plus speech that started with the key press
    var trailMs = 600                  // audio kept after the last speech sample
}

/// Anti-aliased resampling to 16 kHz mono Float32 (AVAudioConverter keeps filter state between calls).
final class PCM16kConverter: @unchecked Sendable {
    private var converter: AVAudioConverter?
    private var inFmt: AVAudioFormat?
    static let outFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16000, channels: 1, interleaved: false)!

    func convert(_ buf: AVAudioPCMBuffer, endOfStream: Bool = false) -> [Float] {
        if converter == nil || inFmt != buf.format {
            converter = AVAudioConverter(from: buf.format, to: Self.outFmt)
            inFmt = buf.format
        }
        guard let conv = converter else { return [] }
        let ratio = 16000.0 / buf.format.sampleRate
        let cap = AVAudioFrameCount(Double(buf.frameLength) * ratio) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: Self.outFmt, frameCapacity: cap) else { return [] }
        var fed = false
        var err: NSError?
        conv.convert(to: out, error: &err) { _, status in
            if fed { status.pointee = endOfStream ? .endOfStream : .noDataNow; return nil }
            fed = true; status.pointee = .haveData; return buf
        }
        guard err == nil, let ch = out.floatChannelData else { return [] }
        return Array(UnsafeBufferPointer(start: ch[0], count: Int(out.frameLength)))
    }

    static func samples(fromFile path: String, maxSeconds: Double = 60) throws -> [Float] {
        let f = try AVAudioFile(forReading: URL(fileURLWithPath: path))
        let frames = AVAudioFrameCount(min(Double(f.length), maxSeconds * f.processingFormat.sampleRate))
        guard let buf = AVAudioPCMBuffer(pcmFormat: f.processingFormat, frameCapacity: frames) else { throw RPCError.failed("buffer") }
        try f.read(into: buf, frameCount: frames)
        return PCM16kConverter().convert(buf, endOfStream: true)
    }
}

/// Microphone -> 16 kHz Float32 chunks. Opens the mic only on `start()`.
final class MicCapture: @unchecked Sendable {
    private let engine = AVAudioEngine()
    private let conv = PCM16kConverter()
    private let running = Locked<Bool>(false)
    private var observer: NSObjectProtocol?
    var isRunning: Bool { running.value }

    func start(_ sink: @escaping @Sendable ([Float]) -> Void) async throws {
        if isRunning { return }
        if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
            _ = await AVCaptureDevice.requestAccess(for: .audio)
        }
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            throw RPCError.denied("microphone permission not granted (System Settings > Privacy > Microphone)")
        }
        try attach(sink)
        running.with { $0 = true }
        // AirPods connecting, a new default input, a call starting: AVAudioEngine stops itself. Re-attach or we go deaf silently.
        if observer == nil {
            observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { self?.reattach(sink, attempt: 1) }
            }
        }
    }

    private func attach(_ sink: @escaping @Sendable ([Float]) -> Void) throws {
        let input = engine.inputNode
        input.removeTap(onBus: 0)
        let fmt = input.outputFormat(forBus: 0)
        guard fmt.sampleRate > 0, fmt.channelCount > 0 else { throw RPCError.failed("no usable microphone input") }
        let c = conv
        input.installTap(onBus: 0, bufferSize: 2048, format: fmt) { buf, _ in
            let s = c.convert(buf)
            if !s.isEmpty { sink(s) }
        }
        engine.prepare()
        try engine.start()
    }

    private func reattach(_ sink: @escaping @Sendable ([Float]) -> Void, attempt: Int) {
        guard isRunning else { return }
        do { engine.stop(); try attach(sink); log("microphone re-attached after an input change") } catch {
            log("microphone re-attach failed (attempt \(attempt)): \(error)")
            if attempt < 10 { DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.reattach(sink, attempt: attempt + 1) } }
        }
    }

    func stop() {
        let was = running.with { r -> Bool in let w = r; r = false; return w }
        guard was else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
    }
}

/// Hands-free local ASR (Mode A) and push-to-talk raw PCM streaming (Mode B).
/// Silero VAD and Parakeet TDT run through Core ML (`cpuAndNeuralEngine`). One consumer task owns all mutable state;
/// everything else talks to it by yielding `Input` values, so there are no locks around the audio path.
actor LocalSpeechEngine {
    enum Input: Sendable { case audio([Float]), ptt(Bool), vocabulary([CustomVocabularyTerm]), stop }
    typealias Emit = @Sendable (String, JObj) -> Void

    private(set) var options: SpeechOptions
    private let emit: Emit
    private var vad: VadManager?
    private var asr: AsrManager?
    private var vadState = VadStreamState.initial()
    private var vadBase = 0
    private var pending: [Float] = []
    private var ring: [Float] = []
    private var ringStart = 0            // absolute sample index of ring[0]
    private var total = 0                // absolute samples received
    private var segStart: Int?
    private var pttActive = false
    private var pttCarry: [Float] = []
    private var pendingVocab: [CustomVocabularyTerm]?
    private var vocabCount = 0
    private var lastAsrMs = 0.0
    private var utterances = 0
    private var task: Task<Void, Never>?
    private var continuation: AsyncStream<Input>.Continuation? { didSet { input.with { [continuation] in $0 = continuation } } }
    private let input = Locked<AsyncStream<Input>.Continuation?>(nil)
    private let mic = MicCapture()
    private var onsetHook: (@Sendable () -> Void)?
    static let maxRing = 16000 * 30
    static let minAsrSamples = 17600   // FluidAudio rejects clips shorter than ~1 s; pad with silence

    init(options: SpeechOptions, emit: @escaping Emit) { self.options = options; self.emit = emit }

    var isLoaded: Bool { asr != nil && vad != nil }
    var isRunning: Bool { task != nil }
    var micRunning: Bool { mic.isRunning }

    func setOnsetHook(_ f: (@Sendable () -> Void)?) { onsetHook = f }

    func status() -> JObj {
        JObj(["loaded": isLoaded, "running": isRunning, "mic": mic.isRunning, "model": options.modelVersion,
              "offline": options.offline, "vocab_terms": vocabCount, "ptt": pttActive, "utterances": utterances,
              "last_asr_ms": lastAsrMs, "encoder_compute": "cpuAndNeuralEngine"])
    }

    // MARK: models

    /// Cached models load with the network disabled, so airplane-mode startup works and a cached model is never
    /// re-downloaded or removed. Only a missing model (first run) may use the network, and only when `offline` is false.
    private func offlineFirst<T>(_ work: () async throws -> T) async throws -> T {
        ModelHub.offlineMode = true
        do { return try await work() } catch {
            if options.offline { throw RPCError.failed("model not cached and offline mode is on: \(error)") }
            ModelHub.offlineMode = false
            defer { ModelHub.offlineMode = true }
            return try await work()
        }
    }

    static func asrVersion(_ s: String) -> AsrModelVersion { s == "ultra" ? .ultra : .v3 }

    func loadModels() async throws {
        if isLoaded { return }
        let ver = Self.asrVersion(options.modelVersion)
        let cfg = VadConfig(defaultThreshold: options.vadThreshold, computeUnits: .cpuAndNeuralEngine)
        vad = try await offlineFirst { try await VadManager(config: cfg) }
        let models = try await offlineFirst { () -> AsrModels in
            let dir = AsrModels.defaultCacheDirectory(for: ver)
            if AsrModels.modelsExist(at: dir) { return try await AsrModels.load(from: dir, version: ver) }
            return try await AsrModels.downloadAndLoad(version: ver)
        }
        asr = AsrManager(config: .default, models: models)
        let terms = VocabularyBuilder.terms()
        await asr?.setCustomVocabulary(terms)
        vocabCount = terms.count
        vadState = await vad!.makeStreamState()
        log("speech models loaded (\(options.modelVersion)), \(terms.count) vocabulary terms, offline=\(ModelHub.offlineMode)")
    }

    /// Download both models into the FluidAudio cache (setup step; needs the network once).
    static func prefetch(version: String) async throws {
        ModelHub.offlineMode = false
        _ = try await VadManager(config: VadConfig(defaultThreshold: 0.6, computeUnits: .cpuAndNeuralEngine))
        _ = try await AsrModels.downloadAndLoad(version: asrVersion(version))
    }

    // MARK: control

    func start(withMic: Bool) async throws {
        try await loadModels()
        if task == nil {
            let (stream, cont) = AsyncStream<Input>.makeStream(bufferingPolicy: .bufferingNewest(512))
            continuation = cont
            task = Task { [weak self] in
                for await item in stream {
                    guard let self else { return }
                    if case .stop = item { return }
                    await self.handle(item)
                }
            }
        }
        if withMic, let cont = continuation {
            try await mic.start { cont.yield(.audio($0)) }
        }
    }

    func stop() {
        mic.stop()
        continuation?.yield(.stop)
        continuation?.finish()
        continuation = nil; task = nil
        pending.removeAll(); ring.removeAll(); segStart = nil; pttActive = false; pttCarry.removeAll()
    }

    /// Audio captured elsewhere (the live engine, while a question is on screen). In order, from any thread.
    nonisolated func yieldAudio(_ s: [Float]) { input.value?.yield(.audio(s)) }

    nonisolated var micOpen: Bool { mic.isRunning }

    /// Hand the microphone to the live engine, and take it back. True when there was a microphone to hand over.
    func pauseMic() -> Bool {
        guard mic.isRunning else { return false }
        mic.stop(); abort()
        return true
    }
    func resumeMic() async throws {
        guard let cont = continuation else { return }
        try await mic.start { cont.yield(.audio($0)) }
    }

    /// Play a clip through the exact path the microphone uses (VAD, PTT, ASR), 100 ms at a time. For tests and evals,
    /// so they can exercise hands-free and push-to-talk without a microphone.
    func inject(samples: [Float], trailingSilenceMs: Int = 1600) async throws {
        guard let cont = continuation else { throw RPCError.failed("speech engine not running; call speech.start first") }
        let all = samples + [Float](repeating: 0, count: trailingSilenceMs * 16)
        var i = 0
        while i < all.count {
            cont.yield(.audio(Array(all[i..<min(i + 1600, all.count)])))
            i += 1600
            try? await Task.sleep(nanoseconds: 2_000_000)
        }
    }
    func setPTT(_ down: Bool) { continuation?.yield(.ptt(down)) }
    func setVocabulary(extra: [String]) {
        let t = VocabularyBuilder.terms(extra: extra)
        continuation?.yield(.vocabulary(t))
        if continuation == nil { pendingVocab = t }
    }

    /// Abort path: drop whatever is in flight without transcribing it. The microphone stays on, because the only thing the paused
    /// orchestrator still listens for is "resume"; closing it here left the app deaf until a restart.
    func abort() {
        segStart = nil; pending.removeAll(); pttActive = false; pttCarry.removeAll()
        vadState = VadStreamState.initial(); vadBase = total
    }

    // MARK: processing (single consumer)

    private func handle(_ item: Input) async {
        switch item {
        case .audio(let s): await onAudio(s)
        case .ptt(let down): onPTT(down)
        case .vocabulary(let t):
            if segStart == nil { await asr?.setCustomVocabulary(t); vocabCount = t.count } else { pendingVocab = t }
        case .stop: break
        }
    }

    private func append(_ s: [Float]) {
        ring.append(contentsOf: s)
        total += s.count
        if ring.count > Self.maxRing { ring.removeFirst(ring.count - Self.maxRing) }
        ringStart = total - ring.count
    }

    private func onPTT(_ down: Bool) {
        if down, !pttActive {
            pttActive = true
            segStart = nil; pending.removeAll()          // Mode B suppresses local transcription for this turn
            let pre = Array(ring.suffix(options.pttPreRollMs * 16))
            emit("audio.ptt_start", JObj(["ts_ms": nowMs(), "rate": 16000, "format": "pcm_s16le", "preroll_ms": pre.count / 16]))
            pttCarry = pre
            flushPTT(final: false)
        } else if !down, pttActive {
            flushPTT(final: true)
            pttActive = false
            vadState = VadStreamState.initial(); vadBase = total; pending.removeAll()
            emit("audio.ptt_end", JObj(["ts_ms": nowMs()]))
        }
    }

    private func flushPTT(final: Bool) {
        let n = 800   // 50 ms frames
        while pttCarry.count >= n || (final && !pttCarry.isEmpty) {
            let take = min(n, pttCarry.count)
            let frame = Array(pttCarry.prefix(take)); pttCarry.removeFirst(take)
            emit("audio.ptt_chunk", JObj(["pcm_b64": Self.pcm16(frame).base64EncodedString(), "rate": 16000]))
        }
    }

    static func pcm16(_ f: [Float]) -> Data {
        var out = [Int16](repeating: 0, count: f.count)
        for i in 0..<f.count { out[i] = Int16(max(-1, min(1, f[i])) * 32767) }
        return out.withUnsafeBytes { Data($0) }
    }

    private func onAudio(_ s: [Float]) async {
        append(s)
        if pttActive { pttCarry.append(contentsOf: s); flushPTT(final: false); return }
        guard let vad else { return }
        pending.append(contentsOf: s)
        let seg = VadSegmentationConfig(minSpeechDuration: 0.12, minSilenceDuration: options.minSilence, maxSpeechDuration: 14.0,
                                        speechPadding: 0.05)
        while pending.count >= VadManager.chunkSize {
            let chunk = Array(pending.prefix(VadManager.chunkSize)); pending.removeFirst(VadManager.chunkSize)
            guard let r = try? await vad.processStreamingChunk(chunk, state: vadState, config: seg) else { continue }
            vadState = r.state
            guard let ev = r.event else { continue }
            let abs = vadBase + ev.sampleIndex
            if ev.isStart {
                if segStart == nil {
                    segStart = max(ringStart, abs - options.preRollMs * 16)
                    onsetHook?()
                    emit("speech.state", JObj(["state": "speech"]))
                }
            } else if let start = segStart {
                let processed = vadBase + vadState.processedSamples
                let end = min(processed, abs + options.trailMs * 16)
                segStart = nil
                await transcribe(absStart: start, absEnd: max(end, start + 1))
            }
        }
    }

    private func transcribe(absStart: Int, absEnd: Int) async {
        let a = max(0, absStart - ringStart), b = min(ring.count, absEnd - ringStart)
        guard b > a, let asr else { return }
        var samples = Self.trimLead(Array(ring[a..<b]))
        if let v = pendingVocab { await asr.setCustomVocabulary(v); vocabCount = v.count; pendingVocab = nil }
        await run(asr: asr, samples: &samples, source: "vad")
    }

    /// Quiet before a single short word makes the decoder invent a sentence around it ("undo" -> "It can be able to undo it").
    /// Clips under 2 s start 40 ms before the first 10 ms frame that carries real energy.
    static func trimLead(_ s: [Float]) -> [Float] {
        guard s.count < 32_000, let peak = s.map({ abs($0) }).max(), peak > 0 else { return s }
        let first = stride(from: 0, to: s.count - 160, by: 160).first { i in s[i..<(i + 160)].contains { abs($0) > peak * 0.08 } } ?? 0
        return Array(s[max(0, first - 640)...])
    }

    private func run(asr: AsrManager, samples: inout [Float], source: String) async {
        let audioMs = samples.count / 16
        if samples.count < Self.minAsrSamples { samples += [Float](repeating: 0, count: Self.minAsrSamples - samples.count) }
        let t0 = nowMs()
        do {
            var st = TdtDecoderState.make()
            let r = try await asr.transcribe(samples, decoderState: &st)
            lastAsrMs = nowMs() - t0
            let text = r.text.trimmingCharacters(in: .whitespacesAndNewlines)
            utterances += 1
            if !text.isEmpty {
                emit("speech.transcript", JObj(["text": text, "confidence": Double(r.confidence), "audio_ms": audioMs,
                                                 "asr_ms": lastAsrMs, "source": source, "model": options.modelVersion]))
            }
        } catch {
            log("asr failed: \(error)")
            emit("speech.error", JObj(["message": "\(error)"]))
        }
    }

    /// Transcribe a clip directly (tests, evals, and `speech.transcribe_file`). Runs the same decoder with the same vocabulary.
    func transcribe(samples input: [Float]) async throws -> JObj {
        try await loadModels()
        guard let asr else { throw RPCError.failed("ASR not loaded") }
        var samples = input
        let audioMs = samples.count / 16
        if samples.count < Self.minAsrSamples { samples += [Float](repeating: 0, count: Self.minAsrSamples - samples.count) }
        let t0 = nowMs()
        var st = TdtDecoderState.make()
        let r = try await asr.transcribe(samples, decoderState: &st)
        lastAsrMs = nowMs() - t0
        return JObj(["text": r.text.trimmingCharacters(in: .whitespacesAndNewlines), "confidence": Double(r.confidence),
                     "audio_ms": audioMs, "asr_ms": lastAsrMs, "rtfx": Double(audioMs) / max(1, lastAsrMs)])
    }

    func transcribe(file: String) async throws -> JObj {
        try await transcribe(samples: PCM16kConverter.samples(fromFile: file))
    }
}
