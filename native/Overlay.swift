import AppKit

/// A small status pill at the bottom of the screen. Never takes focus or clicks,
/// and capture excludes it, so the model does not see it.
final class Overlay {
    private let panel: NSPanel
    private let label = NSTextField(labelWithString: "")
    private let dot = NSView()

    init() {
        panel = NSPanel(
            contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.level = .statusBar
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.ignoresMouseEvents = true
        panel.hidesOnDeactivate = false
        panel.sharingType = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        let back = NSVisualEffectView()
        back.material = .hudWindow
        back.appearance = NSAppearance(named: .darkAqua)
        back.state = .active
        back.wantsLayer = true
        back.layer?.cornerRadius = 20
        label.font = .monospacedDigitSystemFont(ofSize: 15, weight: .medium)
        label.textColor = .white
        label.lineBreakMode = .byTruncatingHead
        dot.wantsLayer = true
        dot.layer?.cornerRadius = 5
        back.addSubview(dot)
        back.addSubview(label)
        panel.contentView = back
    }

    func show(state: String, text: String) {
        guard let screen = NSScreen.screens.first else { return }
        let colors: [String: NSColor] = [
            "listening": .systemRed, "working": .systemBlue, "confirm": .systemOrange, "error": .systemYellow,
        ]
        dot.layer?.backgroundColor = (colors[state] ?? .systemGray).cgColor
        label.stringValue = text
        let width = min(label.intrinsicContentSize.width, 760)
        dot.frame = NSRect(x: 18, y: 15, width: 10, height: 10)
        label.frame = NSRect(x: 38, y: 10, width: width, height: 20)
        let size = NSSize(width: width + 58, height: 40)
        panel.setFrame(
            NSRect(x: screen.frame.midX - size.width / 2, y: screen.visibleFrame.minY + 24, width: size.width, height: 40),
            display: true)
        panel.orderFrontRegardless()
    }
}
