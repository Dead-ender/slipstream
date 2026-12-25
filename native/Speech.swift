import AVFAudio
import Speech

/// On-device speech recognition. The microphone runs only between start() and stop().
/// Each session ends with one `final`, which may be empty, unless a new start() replaces it.
final class Speech {
    private static let finalTimeout = 0.5
    private let bridge: Bridge
    private let engine = AVAudioEngine()
    private let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "en-US"))
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var task: SFSpeechRecognitionTask?
    private var text = ""
    private var session = 0
    private var open = false
    private var stopping = false
    private var finished = ""  // text from stretches of speech that have ended while the key is held
    private var stretch = ""  // what is heard since then
    private var stretchEnded = false
    private var restarts = 0
    private let lock = NSLock()  // guards `request`, which audio threads append to
    private var usingMicrophone = true

    init(bridge: Bridge) { self.bridge = bridge }

    var onDevice: Bool { recognizer?.supportsOnDeviceRecognition ?? false }

    /// Listens to the microphone, or plays a sound file into the recognizer at normal speed.
    func start(file: URL? = nil) {
        // Drop an unfinished session silently: its `final` would pass for the new request.
        open = false
        task?.cancel()
        session += 1
        let id = session
        open = true
        (text, finished, stretch, stretchEnded) = ("", "", "", false)
        (stopping, restarts) = (false, 0)
        recognize(id)
        if let file { feed(file) } else { listen() }
    }

    /// The recognizer may end a task by itself, after a pause for example. While the key is
    /// held that must not end the request, so recognition starts again and the text adds up.
    private func recognize(_ id: Int) {
        let request = SFSpeechAudioBufferRecognitionRequest()
        request.shouldReportPartialResults = true
        request.requiresOnDeviceRecognition = true
        lock.withLock { self.request = request }
        task = recognizer?.recognitionTask(with: request) { result, error in
            DispatchQueue.main.async { [self] in
                guard id == session, open else { return }
                if let result {
                    let heard = result.bestTranscription.formattedString
                    if !heard.isEmpty {
                        // After a pause the recognizer starts its text over, dropping what came before.
                        if stretchEnded || startsOver(heard) { finished = text }
                        (stretch, stretchEnded) = (heard, false)
                        text = finished.isEmpty ? heard : finished + " " + heard
                    }
                    // Metadata arrives with the last result of a stretch.
                    if result.speechRecognitionMetadata != nil { stretchEnded = true }
                    if !result.isFinal { bridge.send("partial", ["text": text]) }
                }
                guard error != nil || result?.isFinal == true else { return }  // silence is reported as an error
                if stopping || restarts == 20 {
                    finish()
                } else {
                    restarts += 1
                    (finished, stretch, stretchEnded) = (text, "", false)
                    recognize(id)
                }
            }
        }
    }

    /// Whether new text replaces the current stretch instead of revising it: much shorter,
    /// and beginning with a different word.
    private func startsOver(_ heard: String) -> Bool {
        let old = stretch.lowercased().split(separator: " "), new = heard.lowercased().split(separator: " ")
        return old.count >= 3 && new.count * 2 <= old.count && old.first != new.first
    }

    private func append(_ buffer: AVAudioPCMBuffer) {
        lock.withLock { request?.append(buffer) }
    }

    private func listen() {
        usingMicrophone = true
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.channelCount > 0, format.sampleRate > 0 else {  // installTap would crash
            bridge.send("error", ["text": "No microphone found"])
            return
        }
        input.removeTap(onBus: 0)
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { [self] buffer, _ in
            append(buffer)
        }
        do {
            try engine.start()
        } catch {
            bridge.send("error", ["text": "Microphone failed: \(error.localizedDescription)"])
        }
    }

    /// For the benchmark. Reports `audio_end` when the last sound has been played in.
    private func feed(_ url: URL) {
        usingMicrophone = false
        Thread.detachNewThread { [self] in
            guard let file = try? AVAudioFile(forReading: url) else {
                bridge.send("error", ["text": "Cannot read \(url.lastPathComponent)"])
                return
            }
            let format = file.processingFormat
            let size = AVAudioFrameCount(format.sampleRate / 50)  // 20 ms, like a live microphone
            var due = Date()
            while file.framePosition < file.length,
                let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: size),
                (try? file.read(into: buffer, frameCount: size)) != nil
            {
                due += Double(buffer.frameLength) / format.sampleRate
                Thread.sleep(until: due)
                append(buffer)
            }
            bridge.send("audio_end", ["t_ns": nowNs()])
        }
    }

    /// Ends the session without reporting anything.
    func cancel() {
        open = false
        task?.cancel()
        task = nil
        stopMicrophone()
    }

    private func stopMicrophone() {
        guard usingMicrophone, engine.isRunning else { return }
        engine.stop()
        engine.inputNode.removeTap(onBus: 0)
    }

    func stop() {
        stopping = true
        stopMicrophone()
        lock.withLock { request?.endAudio() }
        let id = session
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.finalTimeout) { [self] in
            if id == session { finish() }
        }
    }

    private func finish() {
        guard open else { return }
        open = false
        task?.cancel()
        task = nil
        bridge.send("final", ["text": text, "t_ns": nowNs()])
    }
}
