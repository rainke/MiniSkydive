import AVFoundation
import CoreAudio
import Foundation

/// Clean-room AVAudioEngine microphone streamer outputting 24 kHz mono PCM16 chunks
/// with macOS hardware Acoustic Echo Cancellation (AEC), automatic raw-mic fallback
/// when virtual audio devices silence VoiceProcessingIO, and route-change auto-recovery.
public final class MicCaptureEngine {
    public var onPCMChunk: ((Data, Float) -> Void)?
    public var onError: ((String) -> Void)?

    public private(set) var isRunning: Bool = false
    public var isMuted: Bool = false
    public var echoCancellation: Bool = true
    public private(set) var voiceProcessingActive: Bool = false
    public private(set) var isDeliveringZeroSilence: Bool = false

    private var engine = AVAudioEngine()
    private let targetFormat: AVAudioFormat
    private var converter: AVAudioConverter?
    private var monoSourceFormat: AVAudioFormat?
    private var activeInputFormat: AVAudioFormat?
    private var isRequestingPermission: Bool = false
    private var consecutiveZeroBuffers: Int = 0
    private var aecDisabledByFallback: Bool = false
    private var configChangeObserver: NSObjectProtocol?
    private var lastEngineStartAt: TimeInterval = 0
    private var recentRouteChangeTimestamps: [TimeInterval] = []
    private var restartGeneration: UInt64 = 0
    private var isRestartScheduled: Bool = false
    private let defaultInputDeviceAvailable: () -> Bool
    private let lock = NSLock()

    public var isRestarting: Bool {
        lock.lock()
        defer { lock.unlock() }
        return isRestartScheduled
    }

    /// Query CoreAudio for a valid system default audio input device with at least one input channel.
    /// Prevents uncatchable ObjC NSExceptions in `AVAudioIONode.setVoiceProcessingEnabled(true)`
    /// (`AUInterfaceBaseV3: _auv3 != nil`) on Macs without a default microphone (e.g. Mac mini, Issue #27).
    public static func systemHasDefaultAudioInputDevice() -> Bool {
        var deviceID = AudioDeviceID(kAudioObjectUnknown)
        var dataSize = UInt32(MemoryLayout<AudioDeviceID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr,
            0,
            nil,
            &dataSize,
            &deviceID
        )
        guard status == noErr, deviceID != kAudioObjectUnknown else {
            return false
        }

        // Also confirm the default input device exposes at least one input channel.
        var streamAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var streamSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceID, &streamAddr, 0, nil, &streamSize) == noErr,
              streamSize > 0 else {
            return false
        }
        let rawBuf = UnsafeMutableRawPointer.allocate(
            byteCount: Int(streamSize),
            alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { rawBuf.deallocate() }
        guard AudioObjectGetPropertyData(deviceID, &streamAddr, 0, nil, &streamSize, rawBuf) == noErr else {
            return false
        }
        let bufferList = UnsafeMutableAudioBufferListPointer(rawBuf.assumingMemoryBound(to: AudioBufferList.self))
        let totalInputChannels = bufferList.reduce(0) { $0 + Int($1.mNumberChannels) }
        return totalInputChannels > 0
    }

    public init(defaultInputDeviceAvailable: @escaping () -> Bool = MicCaptureEngine.systemHasDefaultAudioInputDevice) {
        self.defaultInputDeviceAvailable = defaultInputDeviceAvailable
        self.targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: 24_000,
            channels: 1,
            interleaved: true
        )!
    }

    deinit {
        if let obs = configChangeObserver {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    public func start() {
        lock.lock()
        if isRunning {
            lock.unlock()
            return
        }

        guard defaultInputDeviceAvailable() else {
            isRunning = false
            lock.unlock()
            NSLog("MiniSkydive: No default audio input device available; skipping microphone capture")
            onError?("No default microphone input device found — voice input disabled (check System Settings → Sound → Input)")
            return
        }

        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        switch status {
        case .denied, .restricted:
            lock.unlock()
            onError?("Microphone permission denied — enable MiniSkydive in System Settings → Privacy & Security → Microphone")
            return
        case .notDetermined:
            if isRequestingPermission {
                lock.unlock()
                return
            }
            isRequestingPermission = true
            lock.unlock()
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                guard let self else { return }
                self.lock.lock()
                self.isRequestingPermission = false
                self.lock.unlock()
                if granted {
                    DispatchQueue.main.async { self.start() }
                } else {
                    self.onError?("Microphone permission denied — enable MiniSkydive in System Settings → Privacy & Security → Microphone")
                }
            }
            return
        case .authorized:
            break
        @unknown default:
            break
        }

        let started = startEngineLocked(useAEC: echoCancellation && !aecDisabledByFallback)
        if !started && echoCancellation && !aecDisabledByFallback {
            NSLog("MiniSkydive: Retrying microphone capture without VoiceProcessingIO")
            aecDisabledByFallback = true
            _ = startEngineLocked(useAEC: false)
        }
        let ok = isRunning
        lock.unlock()
        if !ok {
            onError?("Microphone engine failed to start — check System Settings → Sound → Input")
        }
    }

    private func startEngineLocked(useAEC: Bool) -> Bool {
        if let obs = configChangeObserver {
            NotificationCenter.default.removeObserver(obs)
            configChangeObserver = nil
        }
        isRestartScheduled = false
        guard defaultInputDeviceAvailable() else {
            if engine.isRunning {
                engine.stop()
            }
            isRunning = false
            return false
        }

        let inputNode = engine.inputNode
        inputNode.removeTap(onBus: 0)
        if engine.isRunning {
            engine.stop()
        }
        // Disable VoiceProcessingIO before reset when switching to raw mic, and REUSE `self.engine`
        // rather than reallocating a new AVAudioEngine — deallocating a VoiceProcessingIO AVAudioEngine
        // on macOS with USB/virtual audio devices can throw an uncatchable ObjC NSException in
        // AUGraphNodeIOV3::DeallocateInputBlock() (Issue #21).
        if !useAEC && voiceProcessingActive {
            do {
                try inputNode.setVoiceProcessingEnabled(false)
            } catch {
                NSLog("MiniSkydive: Warning disabling VoiceProcessingIO (%@)", error.localizedDescription)
            }
        }
        engine.reset()

        self.converter = nil
        self.monoSourceFormat = nil
        self.activeInputFormat = nil
        self.voiceProcessingActive = false
        self.consecutiveZeroBuffers = 0
        self.isDeliveringZeroSilence = false

        // Guard against missing/disconnected input device before invoking VoiceProcessingIO or installTap,
        // both of which can raise an uncatchable ObjC NSException when hardware format is 0 Hz / 0 ch (Issue #27).
        let rawInputFmt = inputNode.inputFormat(forBus: 0)
        guard rawInputFmt.sampleRate > 0 && rawInputFmt.channelCount > 0 else {
            NSLog("MiniSkydive: Input node has invalid hardware format (%.0f Hz, %d ch); skipping engine start",
                  rawInputFmt.sampleRate, rawInputFmt.channelCount)
            isRunning = false
            return false
        }

        if useAEC {
            do {
                try inputNode.setVoiceProcessingEnabled(true)
                inputNode.isVoiceProcessingBypassed = false
                inputNode.isVoiceProcessingAGCEnabled = true
#if swift(>=5.9)
                if #available(macOS 14.0, *) {
                    inputNode.voiceProcessingOtherAudioDuckingConfiguration = AVAudioVoiceProcessingOtherAudioDuckingConfiguration(
                        enableAdvancedDucking: false,
                        duckingLevel: .min
                    )
                }
#endif
                // Swift < 5.9 / macOS 13 lacks the macOS 14-only ducking configuration API;
                // AEC voice processing itself stays enabled.
                voiceProcessingActive = true
            } catch {
                voiceProcessingActive = false
                NSLog("MiniSkydive: VoiceProcessing AEC unavailable (%@); using raw mic", error.localizedDescription)
            }
        }

        // The tap format must equal the input hardware format. `outputFormat(forBus:)`
        // reports the VoiceProcessingIO output (often 48 kHz) while Bluetooth microphones
        // can run at 24 kHz, which raises a mismatch/initialization error.
        var hwFormat = inputNode.inputFormat(forBus: 0)
        if hwFormat.sampleRate <= 0 || hwFormat.channelCount <= 0 {
            hwFormat = inputNode.outputFormat(forBus: 0)
        }
        guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0 else {
            NSLog("MiniSkydive: Input node hardware format invalid after setup (%.0f Hz, %d ch); skipping tap",
                  hwFormat.sampleRate, hwFormat.channelCount)
            isRunning = false
            return false
        }
        configureConverter(for: hwFormat)

        let tapBufferFrames = AVAudioFrameCount(max(512, Int(hwFormat.sampleRate * 0.04)))
        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: tapBufferFrames, format: hwFormat) { [weak self] buffer, _ in
            self?.processInputBuffer(buffer)
        }

        do {
            engine.prepare()
            try engine.start()
            isRunning = true
            lastEngineStartAt = ProcessInfo.processInfo.systemUptime
            configChangeObserver = NotificationCenter.default.addObserver(
                forName: .AVAudioEngineConfigurationChange,
                object: engine,
                queue: .main
            ) { [weak self] _ in
                self?.handleAudioRouteChange()
            }
            // VoiceProcessingIO / Bluetooth routes can stop the engine right after start
            // and post an immediate configuration-change notification. Verify the engine is
            // still actually running so microphone capture never silently dies.
            let gen = restartGeneration
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
                self?.verifyEngineHealthy(gen: gen)
            }
            return true
        } catch {
            inputNode.removeTap(onBus: 0)
            engine.stop()
            isRunning = false
            return false
        }
    }

    private func handleAudioRouteChange() {
        lock.lock()
        guard isRunning, !isRestartScheduled else {
            lock.unlock()
            return
        }
        let now = ProcessInfo.processInfo.systemUptime
        let sinceStart = now - lastEngineStartAt
        recentRouteChangeTimestamps = recentRouteChangeTimestamps.filter { (now - $0) <= 8.0 }
        recentRouteChangeTimestamps.append(now)

        // A route/aggregate-device change immediately after start under VoiceProcessingIO
        // (common with Bluetooth headsets) leaves AVAudioEngine stopped. Fall back to the raw
        // microphone instead of ignoring the notification and producing no audio frames.
        if voiceProcessingActive && !aecDisabledByFallback &&
            (sinceStart < 1.5 || recentRouteChangeTimestamps.count >= 2) {
            NSLog("MiniSkydive: Audio engine stopped right after start with VoiceProcessingIO; falling back to raw microphone")
            aecDisabledByFallback = true
            recentRouteChangeTimestamps.removeAll()
        }

        let delay: TimeInterval = recentRouteChangeTimestamps.count >= 4 ? 2.0 : 0.35
        restartGeneration &+= 1
        let gen = restartGeneration
        isRestartScheduled = true
        if let obs = configChangeObserver {
            NotificationCenter.default.removeObserver(obs)
            configChangeObserver = nil
        }
        engine.inputNode.removeTap(onBus: 0)
        if engine.isRunning {
            engine.stop()
        }
        isRunning = false
        lock.unlock()

        NSLog("MiniSkydive: Audio hardware configuration changed; restarting microphone stream in %.2fs", delay)
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self else { return }
            self.lock.lock()
            let shouldProceed = self.isRestartScheduled && (self.restartGeneration == gen)
            self.isRestartScheduled = false
            self.lock.unlock()
            if shouldProceed {
                self.start()
            }
        }
    }

    private func verifyEngineHealthy(gen: UInt64) {
        lock.lock()
        let stillCurrent = isRunning && !isRestartScheduled && restartGeneration == gen
        let engineAlive = engine.isRunning
        lock.unlock()
        guard stillCurrent, !engineAlive else { return }
        NSLog("MiniSkydive: microphone engine stopped unexpectedly after start; restarting capture")
        handleAudioRouteChange()
    }

    private func fallbackToRawMic() {
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.lock.lock()
            guard self.isRunning, self.voiceProcessingActive, !self.aecDisabledByFallback else {
                self.lock.unlock()
                return
            }
            NSLog("MiniSkydive: VoiceProcessingIO delivered silent zeros; switching automatically to raw microphone")
            self.aecDisabledByFallback = true
            self.isRunning = false
            _ = self.startEngineLocked(useAEC: false)
            self.lock.unlock()
        }
    }

    public func stop() {
        lock.lock()
        defer { lock.unlock() }
        restartGeneration &+= 1
        isRestartScheduled = false
        if let obs = configChangeObserver {
            NotificationCenter.default.removeObserver(obs)
            configChangeObserver = nil
        }
        guard isRunning else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        isRunning = false
    }

    private func configureConverter(for input: AVAudioFormat) {
        // Apple Silicon VoiceProcessingIO and multi-channel audio interfaces expose >1 deinterleaved
        // Float32 channels without a channel layout; extract the active mono channel first.
        if input.channelCount > 1,
           input.commonFormat == .pcmFormatFloat32,
           !input.isInterleaved,
           let mono = AVAudioFormat(standardFormatWithSampleRate: input.sampleRate, channels: 1),
           let conv = AVAudioConverter(from: mono, to: targetFormat) {
            activeInputFormat = input
            monoSourceFormat = mono
            converter = conv
            return
        }
        if let conv = AVAudioConverter(from: input, to: targetFormat) {
            if input.channelCount > 1 {
                conv.channelMap = [0]
            }
            activeInputFormat = input
            monoSourceFormat = nil
            converter = conv
        }
    }

    private func processInputBuffer(_ inputBuffer: AVAudioPCMBuffer) {
        guard !isMuted else {
            onPCMChunk?(Data(), 0)
            return
        }
        if converter == nil || activeInputFormat != inputBuffer.format {
            configureConverter(for: inputBuffer.format)
        }
        guard let converter else { return }

        var source = inputBuffer
        if let monoFmt = monoSourceFormat,
           let src = inputBuffer.floatChannelData,
           inputBuffer.frameLength > 0,
           let monoBuf = AVAudioPCMBuffer(pcmFormat: monoFmt, frameCapacity: inputBuffer.frameLength),
           let dst = monoBuf.floatChannelData {
            monoBuf.frameLength = inputBuffer.frameLength
            let chCount = Int(inputBuffer.format.channelCount)
            let frameLen = Int(inputBuffer.frameLength)
            // Pick channel 0 when active, or automatically select the loudest non-zero channel
            var bestCh = 0
            var bestPeak: Float = 0
            let probeCount = min(frameLen, 128)
            for c in 0..<max(1, chCount) {
                var peak: Float = 0
                for i in 0..<probeCount {
                    let v = abs(src[c][i])
                    if v > peak { peak = v }
                }
                if peak > bestPeak {
                    bestPeak = peak
                    bestCh = c
                    if c == 0 && peak > 1e-5 { break }
                }
            }
            memcpy(dst[0], src[bestCh], frameLen * MemoryLayout<Float>.size)
            source = monoBuf
        }

        let ratio = targetFormat.sampleRate / max(1.0, source.format.sampleRate)
        let capacity = AVAudioFrameCount(max(256, Int(ceil(Double(source.frameLength) * ratio)) + 64))
        guard let outBuffer = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: capacity) else { return }

        var supplied = false
        var convError: NSError?
        let status = converter.convert(to: outBuffer, error: &convError) { _, outStatus in
            if supplied {
                outStatus.pointee = .noDataNow
                return nil
            }
            supplied = true
            outStatus.pointee = .haveData
            return source
        }

        guard status != .error, convError == nil, outBuffer.frameLength > 0,
              let channelPtr = outBuffer.int16ChannelData?[0] else {
            return
        }

        let sampleCount = Int(outBuffer.frameLength)
        let byteCount = sampleCount * MemoryLayout<Int16>.size
        let pcmData = Data(bytes: channelPtr, count: byteCount)

        var sumSq: Double = 0
        for i in 0..<sampleCount {
            let s = Double(channelPtr[i]) / 32768.0
            sumSq += s * s
        }
        if sumSq == 0 {
            consecutiveZeroBuffers += 1
            if voiceProcessingActive && !aecDisabledByFallback && consecutiveZeroBuffers == 35 {
                // Virtual audio drivers (ToDesk/Sunlogin/Tencent Meeting/HDMI) can zero out VoiceProcessingIO;
                // automatically switch to raw mic capture instead of staying silent!
                fallbackToRawMic()
                return
            }
            if consecutiveZeroBuffers == 75 {
                isDeliveringZeroSilence = true
                NSLog("MiniSkydive: Microphone input delivered 75 consecutive silent buffers (check System Settings -> Sound -> Input)")
            }
        } else {
            consecutiveZeroBuffers = 0
            if isDeliveringZeroSilence {
                isDeliveringZeroSilence = false
            }
        }
        let rms = sqrt(sumSq / Double(max(1, sampleCount)))
        // Boost gently into visual 0...1 range
        let visualLevel = Float(min(1.0, rms * 6.5))

        onPCMChunk?(pcmData, visualLevel)
    }
}
