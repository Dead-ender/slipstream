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

    init(bridge: Bridge) { self.bridge = bridge }

    var onDevice: Bool { recognizer?.supportsOnDeviceRecognition ?? false }

    func start() {
        // Drop an unfinished session silently: its `final` would pass for the new request.
        open = false
        task?.cancel()
        session += 1
        let id = session
        open = true
        text = ""
        let request = SFSpeechAudioBufferRecognitionRequest()
        request.shouldReportPartialResults = true
        request.requiresOnDeviceRecognition = true
        self.request = request
        let input = engine.inputNode
        input.removeTap(onBus: 0)
        input.installTap(onBus: 0, bufferSize: 1024, format: input.outputFormat(forBus: 0)) { buffer, _ in
            request.append(buffer)
        }
        do {
            try engine.start()
        } catch {
            bridge.send("error", ["text": "Microphone failed: \(error.localizedDescription)"])
        }
        task = recognizer?.recognitionTask(with: request) { result, error in
            DispatchQueue.main.async { [self] in
                guard id == session, open else { return }
                if let result {
                    let heard = result.bestTranscription.formattedString
                    if !heard.isEmpty { text = heard }
                    if result.isFinal { finish() } else { bridge.send("partial", ["text": text]) }
                } else if error != nil {  // silence is reported as an error
                    finish()
                }
            }
        }
    }

    func stop() {
        engine.stop()
        engine.inputNode.removeTap(onBus: 0)
        request?.endAudio()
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
