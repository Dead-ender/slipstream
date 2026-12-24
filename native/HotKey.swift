import Carbon.HIToolbox

/// A system-wide shortcut that reports press and release. Unlike watching the keyboard,
/// this needs no permission: macOS tells us about this one combination and nothing else.
final class HotKey {
    private static var all: [UInt32: HotKey] = [:]
    private static var nextID: UInt32 = 1
    private static let install: Void = {
        var kinds = [kEventHotKeyPressed, kEventHotKeyReleased].map {
            EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32($0))
        }
        InstallEventHandler(
            GetApplicationEventTarget(),
            { _, event, _ in
                var id = EventHotKeyID()
                GetEventParameter(
                    event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID), nil,
                    MemoryLayout<EventHotKeyID>.size, nil, &id)
                let hotKey = HotKey.all[id.id]
                if GetEventKind(event) == UInt32(kEventHotKeyPressed) { hotKey?.onPress() } else { hotKey?.onRelease() }
                return noErr
            }, 2, &kinds, nil, nil)
    }()

    private let id: UInt32
    private let code: Int
    private let modifiers: Int
    private var reference: EventHotKeyRef?
    var onPress: () -> Void = {}
    var onRelease: () -> Void = {}

    init(code: Int, modifiers: Int) {
        id = Self.nextID
        Self.nextID += 1
        (self.code, self.modifiers) = (code, modifiers)
        Self.all[id] = self
        _ = Self.install
    }

    /// While enabled, other apps do not receive the combination. Returns false if it is taken.
    @discardableResult
    func enable(_ on: Bool) -> Bool {
        if on, reference == nil {
            let hotKeyID = EventHotKeyID(signature: 0x534C_4950, id: id)
            return RegisterEventHotKey(
                UInt32(code), UInt32(modifiers), hotKeyID, GetApplicationEventTarget(), 0, &reference) == noErr
        }
        if !on, let old = reference {
            UnregisterEventHotKey(old)
            reference = nil
        }
        return true
    }
}
