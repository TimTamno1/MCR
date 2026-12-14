import AVFoundation
import SwiftUI
import UIKit

struct ContentView: View {
    @StateObject private var pipeline = Pipeline()
    @State private var wifi = NetworkInfo.wifiAddress() ?? "not on Wi-Fi"
    private let refresh = Timer.publish(every: 3, on: .main, in: .common).autoconnect()

    var body: some View {
        HStack(spacing: 0) {
            CameraPreview(session: pipeline.session) { angle in
                pipeline.setOutputAngle(angle)
            }
            .background(Color.black)

            Form {
                Section {
                    HStack(spacing: 8) {
                        Circle()
                            .fill(pipeline.clientConnected ? Color.green : Color.orange)
                            .frame(width: 10, height: 10)
                        Text(pipeline.clientConnected ? "Streaming to PC (\(pipeline.clientDescription))" : "Waiting for the MRC+ PC app")
                    }
                    if pipeline.clientConnected {
                        Text("\(pipeline.sentFps) fps").foregroundStyle(.secondary)
                    }
                    Text("USB: plug the phone into the PC, it connects on its own.")
                        .font(.footnote).foregroundStyle(.secondary)
                    Text("Wi-Fi: \(wifi)   port \(String(Pipeline.port))")
                        .font(.footnote).foregroundStyle(.secondary)
                    if let error = pipeline.cameraError {
                        Text(error).foregroundStyle(.red)
                    }
                } header: {
                    Text("MRC+")
                }

                Section("Background removal") {
                    Picker("Done on", selection: $pipeline.settings.removeOnPhone) {
                        Text("Phone").tag(true)
                        Text("PC").tag(false)
                    }
                    .pickerStyle(.segmented)
                    if pipeline.settings.removeOnPhone {
                        Picker("Quality", selection: $pipeline.settings.quality) {
                            ForEach(MaskQuality.allCases) { Text($0.rawValue).tag($0) }
                        }
                        .pickerStyle(.segmented)
                    }
                }

                Section("Video") {
                    Picker("Resolution", selection: $pipeline.settings.resolution) {
                        ForEach(Resolution.allCases) { Text($0.rawValue).tag($0) }
                    }
                    .pickerStyle(.segmented)
                    Picker("Frame rate", selection: $pipeline.settings.fps) {
                        Text("30 fps").tag(30)
                        Text("60 fps").tag(60)
                    }
                    .pickerStyle(.segmented)
                    VStack(alignment: .leading) {
                        Text("Bitrate: \(Int(pipeline.settings.bitrateMbps)) Mbps")
                        Slider(value: $pipeline.settings.bitrateMbps, in: 4...40, step: 1)
                    }
                    Toggle("Flip upside down", isOn: $pipeline.settings.flip)
                }
            }
            .frame(width: 380)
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
