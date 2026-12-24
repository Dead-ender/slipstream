import AVFoundation
import AppKit
import Speech

/// Holds the macOS permissions and does what only a native app can: capture, speech,
/// the talk key, input events and the overlay. All decisions are made in Python.
final class App: NSObject, NSApplicationDelegate {
    private static let rightOption: UInt16 = 61
    private static let escape: UInt16 = 53
    private static let tapLimit: UInt64 = 200_000_000

    private let bridge: Bridge
    private let capture: Capture
    private let speech: Speech
    private let overlay = Overlay()
    private var monitor: Any?
    private var pressedAt: UInt64?
    private var talking = false
    private var confirming = false

    init(bridge: Bridge) {
        self.bridge = bridge
        capture = Capture(bridge: bridge)
        speech = Speech(bridge: bridge)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        bridge.onMessage = { [self] in receive($0) }
        bridge.onClose = { NSApp.terminate(nil) }
        bridge.start()
        NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [self] _ in Task { await capture.restart() } }
        Task { @MainActor in
            await requestPermissions()
            monitor = NSEvent.addGlobalMonitorForEvents(matching: [.flagsChanged, .keyDown]) { [self] in key($0) }
            if CGPreflightScreenCaptureAccess() { await capture.start() }
        }
    }

    private func requestPermissions() async {
        let screen = CGPreflightScreenCaptureAccess() || CGRequestScreenCaptureAccess()
        let prompt = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        let accessibility = AXIsProcessTrustedWithOptions(prompt)
        let microphone = await AVCaptureDevice.requestAccess(for: .audio)
        let recognition = await withCheckedContinuation { done in
            SFSpeechRecognizer.requestAuthorization { done.resume(returning: $0 == .authorized) }
        }
        bridge.send(
            "permissions",
            [
                "Screen Recording": screen, "Accessibility": accessibility, "Microphone": microphone,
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
        case "input":
            var ack: [String: Any] = ["id": m["id"] ?? 0]
            do { try Input.perform(m) } catch let e as Input.Failure { ack["error"] = e.reason } catch {
                ack["error"] = error.localizedDescription
            }
            bridge.send("ack", ack)
        default:
            break
        }
    }

    private func key(_ event: NSEvent) {
        if event.cgEvent?.getIntegerValueField(.eventSourceUserData) == Input.marker { return }
        if event.type == .keyDown {
            if event.keyCode == Self.escape { bridge.send("esc") }
            return
        }
        guard event.keyCode == Self.rightOption else { return }
        if event.modifierFlags.contains(.option) { talkKeyDown() } else { talkKeyUp() }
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

guard CommandLine.arguments.count == 2, let bridge = Bridge(path: CommandLine.arguments[1]) else {
    FileHandle.standardError.write(Data("Slipstream.app is started by `python -m slipstream`.\n".utf8))
    exit(1)
}
let app = NSApplication.shared
let delegate = App(bridge: bridge)
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
