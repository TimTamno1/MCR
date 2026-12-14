import Foundation
import Network

/// TCP server the PC app connects to. Works over Wi-Fi, and over the USB cable through
/// Apple's usbmux tunnel (the PC connects to this port on the phone's loopback).
///
/// Wire format (little-endian), see docs/protocol.md:
///   "MRCP" | version u8 (=1) | type u8 | flags u8 | reserved u8 | timestamp_us u64 | length u32 | payload
///   type 1 = stream info (JSON), type 2 = H.264 Annex-B access unit (flags bit0 = keyframe)
/// PC -> phone: "K" = send a keyframe; "S" + u32 length + JSON = new stream settings.
final class StreamServer {
    var onClientChange: ((Bool, String) -> Void)?
    var onKeyframeRequest: (() -> Void)?
    var onSettings: ((Data) -> Void)?
    private var inbox = Data()

    private let port: UInt16
    private let queue = DispatchQueue(label: "mrcplus.net", qos: .userInteractive)
    private var listener: NWListener?
    private var connection: NWConnection?
    private var pendingBytes = 0
    private var waitingForKeyframe = false
    private let maxPendingBytes = 3_000_000

    private let lock = NSLock()
    private var clientFlag = false
    var hasClient: Bool {
        lock.lock(); defer { lock.unlock() }
        return clientFlag
    }

    init(port: UInt16) { self.port = port }

    func start() {
        queue.async { self.startListener() }
    }

    private func startListener() {
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        let params = NWParameters(tls: nil, tcp: tcp)
        params.allowLocalEndpointReuse = true
        guard let nwPort = NWEndpoint.Port(rawValue: port), let l = try? NWListener(using: params, on: nwPort) else {
            queue.asyncAfter(deadline: .now() + 1) { self.startListener() }
            return
        }
        l.service = NWListener.Service(name: "MRC+", type: "_mrcplus._tcp")
        l.newConnectionHandler = { [weak self] c in self?.accept(c) }
        l.stateUpdateHandler = { [weak self] state in
            if case .failed = state {
                l.cancel()
                self?.queue.asyncAfter(deadline: .now() + 1) { self?.startListener() }
            }
        }
        l.start(queue: queue)
        listener = l
    }

    private func setClient(_ value: Bool) {
        lock.lock(); clientFlag = value; lock.unlock()
    }

    private func accept(_ c: NWConnection) {
        connection?.cancel()
        connection = c
        inbox = Data()
        pendingBytes = 0
        waitingForKeyframe = false

        var description = "Wi-Fi"
        if case .hostPort(let host, _) = c.endpoint {
            let h = "\(host)"
            description = (h.hasPrefix("127.") || h == "::1" || h.contains("::ffff:127.")) ? "USB cable" : "Wi-Fi (\(h))"
        }

        c.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                self.setClient(true)
                self.onClientChange?(true, description)
                self.receive(on: c)
            case .failed, .cancelled:
                if self.connection === c {
                    self.connection = nil
                    self.setClient(false)
                    self.onClientChange?(false, "")
                }
            default:
                break
            }
        }
        c.start(queue: queue)
    }

    private func receive(on c: NWConnection) {
        c.receive(minimumIncompleteLength: 1, maximumLength: 4096) { [weak self] data, _, isComplete, error in
            guard let self else { return }
            if let data, self.connection === c {
                self.inbox.append(data)
                self.parseInbox()
            }
            if isComplete || error != nil {
                c.cancel()
                return
            }
            self.receive(on: c)
        }
    }

    private func parseInbox() {
        while let first = inbox.first {
            if first == 0x4B {  // "K"
                inbox.removeFirst()
                onKeyframeRequest?()
            } else if first == 0x53 {  // "S" + length + JSON
                guard inbox.count >= 5 else { return }
                let b = [UInt8](inbox.prefix(5))
                let length = Int(b[1]) | Int(b[2]) << 8 | Int(b[3]) << 16 | Int(b[4]) << 24
                guard length < 65536 else { inbox.removeAll(); return }
                guard inbox.count >= 5 + length else { return }
                let json = inbox.subdata(in: inbox.startIndex + 5 ..< inbox.startIndex + 5 + length)
                inbox.removeFirst(5 + length)
                onSettings?(json)
            } else {
                inbox.removeFirst()
            }
        }
    }

    func sendInfo(_ json: String) {
        send(type: 1, flags: 0, timestamp: 0, payload: Data(json.utf8), droppable: false)
    }

    func sendFrame(_ data: Data, keyframe: Bool, timestampUs: UInt64) {
        send(type: 2, flags: keyframe ? 1 : 0, timestamp: timestampUs, payload: data, droppable: true)
    }

    private func send(type: UInt8, flags: UInt8, timestamp: UInt64, payload: Data, droppable: Bool) {
        queue.async {
            guard let c = self.connection else { return }
            let isKey = flags & 1 == 1
            if droppable {
                // Link can't keep up: drop frames instead of building latency, resume on a keyframe.
                if self.pendingBytes > self.maxPendingBytes {
                    self.waitingForKeyframe = true
                    self.onKeyframeRequest?()
                    return
                }
                if self.waitingForKeyframe {
                    if !isKey { return }
                    self.waitingForKeyframe = false
                }
            }
            var packet = Data(capacity: 20 + payload.count)
            packet.append(contentsOf: [0x4D, 0x52, 0x43, 0x50, 1, type, flags, 0])
            withUnsafeBytes(of: timestamp.littleEndian) { packet.append(contentsOf: $0) }
            withUnsafeBytes(of: UInt32(payload.count).littleEndian) { packet.append(contentsOf: $0) }
            packet.append(payload)
            let size = packet.count
            self.pendingBytes += size
            c.send(content: packet, completion: .contentProcessed { [weak self] _ in
                guard let self else { return }
                self.pendingBytes = max(0, self.pendingBytes - size)
            })
        }
    }
}
