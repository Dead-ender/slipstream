import AppKit

/// Posts mouse and keyboard events, only to apps the user lets us control.
enum Input {
    struct Failure: Error {
        let reason: String
        var denied = false
    }

    /// Wraps the posting of Esc, which is also our own stop shortcut while the agent works.
    static var aroundEscape: (() -> Void) -> Void = { $0() }

    private static let source: CGEventSource? = {
        let source = CGEventSource(stateID: .privateState)  // ignores keys the user is holding
        return source
    }()

    private static let keys: [String: CGKeyCode] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
        "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
        "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31,
        "u": 32, "[": 33, "i": 34, "p": 35, "return": 36, "enter": 36, "l": 37, "j": 38, "'": 39,
        "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48,
        "space": 49, "`": 50, "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
        "home": 115, "pageup": 116, "forwarddelete": 117, "end": 119, "pagedown": 121,
        "left": 123, "right": 124, "down": 125, "up": 126,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
        "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    ]
    private static let modifiers: [String: CGEventFlags] = [
        "cmd": .maskCommand, "command": .maskCommand, "shift": .maskShift, "ctrl": .maskControl,
        "control": .maskControl, "alt": .maskAlternate, "option": .maskAlternate, "opt": .maskAlternate,
        "fn": .maskSecondaryFn,
    ]

    static func perform(_ m: [String: Any]) throws {
        let point = CGPoint(x: m["x"] as? Double ?? 0, y: m["y"] as? Double ?? 0)
        let text = m["text"] as? String ?? ""
        let kind = m["kind"] as? String
        switch kind {
        case "click", "scroll": try requireControl(of: app(at: point))
        case "type", "key": try requireControl(of: NSWorkspace.shared.frontmostApplication)
        default: break
        }
        switch kind {
        case "move":
            mouse(.mouseMoved, point)
        case "click":
            mouse(.mouseMoved, point)
            mouse(.leftMouseDown, point)
            mouse(.leftMouseUp, point)
        case "scroll":
            mouse(.mouseMoved, point)
            let dy = Int32(clamping: m["dy"] as? Int ?? 0)
            CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 1, wheel1: dy, wheel2: 0, wheel3: 0)?
                .post(tap: .cghidEventTap)
        case "type":
            type(text)
        case "key":
            try press(text)
        case "open":
            try openApp(text)
        default:
            throw Failure(reason: "unknown command")
        }
    }

    /// With `ask`, macOS asks the user about apps they have not allowed yet. The answer comes
    /// later, so the result describes only what is allowed now.
    @discardableResult
    static func canControl(_ bundles: [String], ask: Bool = false) -> Bool {
        var options: [String: Any] = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: ask]
        if #available(macOS 27.3, *) {
            options[kAXTrustedCheckOptionTargetBundleIdentifier as String] = bundles
        }
        return AXIsProcessTrustedWithOptions(options as CFDictionary)
    }

    private static func requireControl(of app: NSRunningApplication?) throws {
        guard let bundle = app?.bundleIdentifier, canControl([bundle], ask: true) else {
            throw Failure(reason: "Slipstream may not control \(app?.localizedName ?? "this app")", denied: true)
        }
    }

    /// The app a click at this point would reach.
    ///
    /// The Dock and the window server keep invisible windows over the whole screen, so the
    /// topmost window is often not the answer. Outside the menu bar and Dock areas, only
    /// ordinary apps count.
    static func app(at point: CGPoint) -> NSRunningApplication? {
        if let screen = NSScreen.screens.first, screen.frame.width > point.x, screen.frame.height > point.y {
            let fromBottom = screen.frame.height - point.y  // AppKit counts upward
            if fromBottom > screen.visibleFrame.maxY { return NSWorkspace.shared.menuBarOwningApplication }
            if !screen.visibleFrame.contains(CGPoint(x: point.x, y: fromBottom)) {
                return NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dock").first
            }
        }
        let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        let windows = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] ?? []
        for window in windows {  // front to back
            guard let pid = window[kCGWindowOwnerPID as String] as? pid_t, pid != getpid(),
                window[kCGWindowAlpha as String] as? Double ?? 1 > 0,
                let raw = window[kCGWindowBounds as String] as? NSDictionary,
                let bounds = CGRect(dictionaryRepresentation: raw), bounds.contains(point)
            else { continue }
            let app = NSRunningApplication(processIdentifier: pid)
            if app == nil || app?.bundleIdentifier == "com.apple.dock" { continue }
            return app
        }
        // Nothing but the desktop, which belongs to the Finder.
        return NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.finder").first
    }

    private static func mouse(_ type: CGEventType, _ point: CGPoint) {
        let event = CGEvent(mouseEventSource: source, mouseType: type, mouseCursorPosition: point, mouseButton: .left)
        event?.flags = []
        if type != .mouseMoved { event?.setIntegerValueField(.mouseEventClickState, value: 1) }
        event?.post(tap: .cghidEventTap)
    }

    private static func key(_ code: CGKeyCode, _ flags: CGEventFlags = [], text: String? = nil) {
        for down in [true, false] {
            let event = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: down)
            event?.flags = flags
            if let text {
                let units = Array(text.utf16)
                event?.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
            }
            event?.post(tap: .cghidEventTap)
        }
    }

    private static func type(_ text: String) {
        var run = ""
        func flush() {
            if !run.isEmpty { key(0, text: run) }
            run = ""
        }
        for character in text {
            switch character {
            case "\n", "\r\n": flush(); key(36)
            case "\t": flush(); key(48)
            default: run.append(character)
            }
        }
        flush()
    }

    private static func press(_ combo: String) throws {
        var parts = combo.split(separator: "+", omittingEmptySubsequences: false).map(String.init)
        guard let name = parts.popLast(), let code = keys[name] else {
            throw Failure(reason: "unknown key: \(combo)")
        }
        var flags: CGEventFlags = []
        for part in parts {
            guard let flag = modifiers[part] else { throw Failure(reason: "unknown modifier: \(part)") }
            flags.insert(flag)
        }
        if code == 53 { aroundEscape { key(code, flags) } } else { key(code, flags) }
    }

    private static func openApp(_ name: String) throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        process.arguments = ["-a", name]
        process.standardError = FileHandle.nullDevice
        try process.run()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw Failure(reason: "no app named \(name)") }
    }
}
