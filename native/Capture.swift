import CoreImage
import ScreenCaptureKit

/// Streams the main display. macOS delivers a frame only when the screen changes.
///
/// Python grants one credit per frame it is ready for. Between credits only the newest
/// frame is kept, unencoded, so a slow consumer costs nothing and never sees old pixels.
final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    static let width = 1280
    private let bridge: Bridge
    private let queue = DispatchQueue(label: "capture")
    private let context = CIContext(options: [.cacheIntermediates: false])
    private var stream: SCStream?
    private var starting = false
    private var startAgain = false
    private var newest: (buffer: CVPixelBuffer, time: UInt64)?
    private var credits = 0
    private var seq = 0
    private var scale = 1.0

    init(bridge: Bridge) { self.bridge = bridge }

    /// One start at a time: display changes arrive in bursts, and two streams would leak one.
    @MainActor func restart() async {
        startAgain = true
        guard !starting else { return }
        starting = true
        while startAgain {
            startAgain = false
            try? await stream?.stopCapture()
            stream = nil
            await start()
        }
        starting = false
    }

    @MainActor private func start() async {
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) else {
                throw NSError(domain: "Slipstream", code: 1, userInfo: [NSLocalizedDescriptionKey: "no main display"])
            }
            let me = content.applications.filter { $0.processID == getpid() }
            let filter = SCContentFilter(display: display, excludingApplications: me, exceptingWindows: [])
            let config = SCStreamConfiguration()
            let factor = Double(Self.width) / Double(display.width)
            config.width = Self.width
            config.height = Int((Double(display.height) * factor).rounded())
            config.minimumFrameInterval = CMTime(value: 1, timescale: 30)
            config.pixelFormat = kCVPixelFormatType_32BGRA
            config.showsCursor = false  // the pointer would look like a change to the target
            config.queueDepth = 4
            let stream = SCStream(filter: filter, configuration: config, delegate: self)
            try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
            queue.sync { self.scale = factor }
            try await stream.startCapture()
            self.stream = stream
        } catch {
            bridge.send("capture_lost", ["text": "Screen capture failed: \(error.localizedDescription)"])
        }
    }

    func addCredit() {
        queue.async { [self] in
            credits += 1
            sendIfPossible()
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen,
            let info = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false)
                as? [[SCStreamFrameInfo: Any]],
            let raw = info.first?[.status] as? Int, SCFrameStatus(rawValue: raw) == .complete,
            let buffer = sample.imageBuffer
        else { return }
        let time = CMTimeConvertScale(sample.presentationTimeStamp, timescale: 1_000_000_000, method: .default)
        newest = (buffer, UInt64(max(0, time.value)))
        sendIfPossible()
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        bridge.send("capture_lost", ["text": "Screen capture stopped: \(error.localizedDescription)"])
        Task { @MainActor in
            try? await Task.sleep(for: .seconds(1))
            await restart()
        }
    }

    private func sendIfPossible() {
        guard credits > 0, let (buffer, time) = newest else { return }
        let quality = CIImageRepresentationOption(rawValue: kCGImageDestinationLossyCompressionQuality as String)
        guard
            let jpeg = context.jpegRepresentation(
                of: CIImage(cvPixelBuffer: buffer), colorSpace: CGColorSpace(name: CGColorSpace.sRGB)!,
                options: [quality: 0.8])
        else { return }
        newest = nil
        credits -= 1
        seq += 1
        bridge.send(
            "frame",
            [
                "seq": seq, "t_ns": time, "scale": scale,
                "width": CVPixelBufferGetWidth(buffer), "height": CVPixelBufferGetHeight(buffer),
            ], payload: jpeg)
    }
}
