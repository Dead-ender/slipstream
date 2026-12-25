import AVFoundation
import AppKit
import Carbon.HIToolbox
import Speech

/// Holds the macOS permissions and does what only a native app can: capture, speech,
/// the talk key, input events and the overlay. All decisions are made in Python.
final class App: NSObject, NSApplicationDelegate {
    private static let tapLimit: UInt64 = 200_000_000

    private let bridge: Bridge
    private let capture: Capture
    private let speech: Speech
    private let overlay = Overlay()
    private let talkKey = HotKey(code: kVK_ANSI_S, modifiers: controlKey | optionKey)
    private let stopKey = HotKey(code: kVK_Escape, modifiers: 0)  // enabled only while working
    private var active = false
    private var postingEscape = false
    private var pressedAt: UInt64?
    private var talking = false
    private var confirming = false
    /// Started by the speech benchmark: no capture, keys or input, and no other permissions.
    private let speechOnly = CommandLine.arguments.contains("--speech-only")

    init(bridge: Bridge) {
        self.bridge = bridge
        capture = Capture(bridge: bridge)
        speech = Speech(bridge: bridge)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        bridge.onMessage = { [self] in receive($0) }
        bridge.onClose = { NSApp.terminate(nil) }
        bridge.start()
        if speechOnly {
            SFSpeechRecognizer.requestAuthorization { [self] status in
                let allowed = status == .authorized
                bridge.send("permissions", ["Speech Recognition": allowed, "On-device speech model": speech.onDevice])
            }
            return
        }
        NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [self] _ in Task { await capture.restart() } }
        Task { @MainActor in
            await requestPermissions()
            setUpKeys()
            // Capture can only leave out apps that already have a window on screen.
            overlay.show(state: "idle", text: "Hold Control+Option+S and speak")
            if CGPreflightScreenCaptureAccess() { await capture.restart() }
        }
    }

    private func requestPermissions() async {
        let screen = CGPreflightScreenCaptureAccess() || CGRequestScreenCaptureAccess()
        // Apps to ask about now. Any other app is asked about when a request first needs it.
        let apps = Array(CommandLine.arguments.dropFirst(2))
        let control = apps.isEmpty ? AXIsProcessTrusted() : Input.canControl(apps, ask: true)
        let controlName = "Control of " + (apps.isEmpty ? "at least one app" : apps.joined(separator: ", "))
        let microphone = await AVCaptureDevice.requestAccess(for: .audio)
        let recognition = await withCheckedContinuation { done in
            SFSpeechRecognizer.requestAuthorization { done.resume(returning: $0 == .authorized) }
        }
        bridge.send(
            "permissions",
            [
                "Screen Recording": screen, controlName: control, "Microphone": microphone,
                "Speech Recognition": recognition, "On-device speech model": speech.onDevice,
            ])
    }

    private func receive(_ m: [String: Any]) {
        switch m["type"] as? String {
        case "credit":
            capture.addCredit()
        case "overlay":
            let state = m["state"] as? String ?? ""
            confirming = state == "confirm"
            overlay.show(state: state, text: m["text"] as? String ?? "")
        case "active":  // a request is running, so Esc belongs to us
            active = m["on"] as? Bool ?? false
            if !postingEscape { stopKey.enable(active) }
        case "cancel_speech":
            speech.cancel()
        case "play":  // benchmark only
            bridge.send("talk_start", ["t_ns": nowNs()])
            speech.start(file: URL(fileURLWithPath: m["path"] as? String ?? ""))
        case "release":
            bridge.send("talk_end", ["t_ns": nowNs()])
            speech.stop()
        case "input" where m["kind"] as? String == "open":  // may take a while, so not on this thread
            DispatchQueue.global().async { [self] in perform(m) }
        case "input":
            perform(m)
        default:
            break
        }
    }

    private func perform(_ m: [String: Any]) {
        var ack: [String: Any] = ["id": m["id"] ?? 0]
        do { try Input.perform(m) } catch let e as Input.Failure {
            ack["error"] = e.reason
            ack["denied"] = e.denied
        } catch {
            ack["error"] = error.localizedDescription
        }
        bridge.send("ack", ack)
    }

    private func setUpKeys() {
        talkKey.onPress = { [self] in talkKeyDown() }
        talkKey.onRelease = { [self] in talkKeyUp() }
        stopKey.onPress = { [self] in bridge.send("esc") }
        if !talkKey.enable(true) { bridge.send("error", ["text": "Control+Option+S is used by another app"]) }
        Input.aroundEscape = { [self] post in
            postingEscape = true
            stopKey.enable(false)
            post()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { [self] in
                postingEscape = false
                stopKey.enable(active)
            }
        }
    }

    private func talkKeyDown() {
        guard pressedAt == nil else { return }
        let time = nowNs()
        pressedAt = time
        if confirming {
            // A tap means yes. Only a longer press is new speech.
            DispatchQueue.main.asyncAfter(deadline: .now() + .nanoseconds(Int(Self.tapLimit))) { [self] in
                if pressedAt == time { talk() }
            }
        } else {
            talk()
        }
    }

    private func talk() {
        talking = true
        bridge.send("talk_start", ["t_ns": nowNs()])
        speech.start()
    }

    private func talkKeyUp() {
        guard pressedAt != nil else { return }
        pressedAt = nil
        if talking {
            talking = false
            bridge.send("talk_end", ["t_ns": nowNs()])
            speech.stop()
        } else {
            bridge.send("tap")
        }
    }
}

guard CommandLine.arguments.count >= 2, let bridge = Bridge(path: CommandLine.arguments[1]) else {
    FileHandle.standardError.write(Data("Slipstream.app is started by `python -m slipstream`.\n".utf8))
    exit(1)
}
let app = NSApplication.shared
let delegate = App(bridge: bridge)
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
