import Foundation

func nowNs() -> UInt64 { clock_gettime_nsec_np(CLOCK_UPTIME_RAW) }  // same clock as Python's monotonic_ns

/// The Unix-socket link to Python. Format: 4-byte big-endian header length, JSON header, payload.
final class Bridge {
    private let fd: Int32
    private let writes = DispatchQueue(label: "bridge.write")
    var onMessage: ([String: Any]) -> Void = { _ in }
    var onClose: () -> Void = {}

    init?(path: String) {
        fd = socket(AF_UNIX, SOCK_STREAM, 0)
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let capacity = MemoryLayout.size(ofValue: address.sun_path)
        guard fd >= 0, path.utf8.count < capacity else { return nil }
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: path.utf8) }
        let size = socklen_t(MemoryLayout<sockaddr_un>.size)
        let connected = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, size) }
        }
        guard connected == 0 else { return nil }
        var on: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
    }

    func start() {
        Thread.detachNewThread { [self] in
            while let head = read(4) {
                let length = head.reduce(0) { $0 << 8 | Int($1) }
                guard let body = read(length),
                    let message = try? JSONSerialization.jsonObject(with: body) as? [String: Any]
                else { break }
                DispatchQueue.main.async { self.onMessage(message) }
            }
            DispatchQueue.main.async { self.onClose() }
        }
    }

    func send(_ type: String, _ fields: [String: Any] = [:], payload: Data = Data()) {
        var header = fields
        header["type"] = type
        header["size"] = payload.count
        guard let json = try? JSONSerialization.data(withJSONObject: header) else { return }
        var packet = withUnsafeBytes(of: UInt32(json.count).bigEndian) { Data($0) }
        packet.append(json)
        packet.append(payload)
        writes.async { [self] in
            packet.withUnsafeBytes { buffer in
                var sent = 0
                while sent < buffer.count {
                    let n = write(fd, buffer.baseAddress! + sent, buffer.count - sent)
                    if n < 0 && errno == EINTR { continue }
                    if n <= 0 { return }
                    sent += n
                }
            }
        }
    }

    private func read(_ count: Int) -> Data? {
        var data = Data(count: count)
        var got = 0
        while got < count {
            let n = data.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress! + got, count - got) }
            if n < 0 && errno == EINTR { continue }
            if n <= 0 { return nil }
            got += n
        }
        return data
    }
}
