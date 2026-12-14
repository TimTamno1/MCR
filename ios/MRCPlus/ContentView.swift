import AVFoundation
import SwiftUI
import UIKit

struct ContentView: View {
    @StateObject private var pipeline = Pipeline()
    @State private var wifi = NetworkInfo.wifiAddress() ?? "not on Wi-Fi"
    private let refresh = Timer.publish(every: 3, on: .main, in: .common).autoconnect()

    var body: some View {
        ZStack(alignment: .topLeading) {
            CameraPreview(session: pipeline.session) { angle in
                pipeline.setOutputAngle(angle)
            }
            .background(Color.black)
            .ignoresSafeArea()

            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    Circle()
                        .fill(pipeline.clientConnected ? Color.green : Color.orange)
                        .frame(width: 10, height: 10)
                    Text(pipeline.clientConnected ? "Connected to PC (\(pipeline.clientDescription))" : "Waiting for the MRC+ PC app")
                        .font(.headline)
                }
                if pipeline.clientConnected {
                    Text("\(pipeline.sentFps) fps  ·  \(pipeline.settings.resolution.rawValue) \(pipeline.settings.fps)  ·  cut-out: \(pipeline.settings.removeOnPhone ? "phone" : "off")")
                        .font(.subheadline.monospacedDigit())
                } else {
                    Text("USB: plug into the PC.  Wi-Fi: \(wifi)")
                        .font(.subheadline)
                }
                if let error = pipeline.cameraError {
                    Text(error).font(.subheadline).foregroundStyle(.red)
                }
                Text("Settings are changed in the MRC+ app on your PC.")
                    .font(.caption).foregroundStyle(.secondary)
            }
            .padding(12)
            .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 14))
            .padding(16)
        }
        .onAppear {
            UIApplication.shared.isIdleTimerDisabled = true
            pipeline.start()
        }
        .onReceive(refresh) { _ in
            wifi = NetworkInfo.wifiAddress() ?? "not on Wi-Fi"
        }
    }
}
struct CameraPreview: UIViewRepresentable {
    let session: AVCaptureSession
    let onAngle: (CGFloat) -> Void

    func makeUIView(context: Context) -> PreviewView {
        let view = PreviewView()
        view.previewLayer.session = session
        view.previewLayer.videoGravity = .resizeAspect
        view.onAngle = onAngle
        return view
    }

    func updateUIView(_ uiView: PreviewView, context: Context) {}

    final class PreviewView: UIView {
        var onAngle: ((CGFloat) -> Void)?
        override class var layerClass: AnyClass { AVCaptureVideoPreviewLayer.self }
        var previewLayer: AVCaptureVideoPreviewLayer { layer as! AVCaptureVideoPreviewLayer }

        override func layoutSubviews() {
            super.layoutSubviews()
            let orientation = window?.windowScene?.interfaceOrientation ?? .landscapeRight
            let angle: CGFloat = orientation == .landscapeLeft ? 180 : 0
            if let c = previewLayer.connection, c.isVideoRotationAngleSupported(angle) {
                c.videoRotationAngle = angle
            }
            onAngle?(angle)
        }
    }
}

enum NetworkInfo {
    static func wifiAddress() -> String? {
        var result: String?
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return nil }
        defer { freeifaddrs(ifaddr) }
        for pointer in sequence(first: first, next: { $0.pointee.ifa_next }) {
            let iface = pointer.pointee
            guard let addr = iface.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET),
                  String(cString: iface.ifa_name) == "en0" else { continue }
            var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            if getnameinfo(addr, socklen_t(addr.pointee.sa_len), &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST) == 0 {
                result = String(cString: host)
            }
        }
        return result
    }
}
