import AVFoundation
import CoreImage
import Foundation
import QuartzCore
import UIKit
import Vision

/// Camera -> (optional person segmentation) -> pack -> H.264 -> TCP.
final class Pipeline: NSObject, ObservableObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    static let port: UInt16 = 28740

    @Published var settings = StreamSettings() {
        didSet { apply(settings, old: oldValue) }
    }
    @Published private(set) var clientConnected = false
    @Published private(set) var clientDescription = ""
    @Published private(set) var sentFps = 0
    @Published private(set) var cameraError: String?

    let session = AVCaptureSession()
    private let sessionQueue = DispatchQueue(label: "mrcplus.session")
    private let videoQueue = DispatchQueue(label: "mrcplus.video", qos: .userInteractive)
    private let segQueue = DispatchQueue(label: "mrcplus.segmentation", qos: .userInitiated)
    private let videoOutput = AVCaptureVideoDataOutput()

    private let server = StreamServer(port: Pipeline.port)
    private let encoder = H264Encoder()
    private let segmentation = VNGeneratePersonSegmentationRequest()
    private let sequenceHandler = VNSequenceRequestHandler()
    private let ciContext = CIContext(options: [.workingColorSpace: NSNull(), .outputColorSpace: NSNull(), .cacheIntermediates: false])
    private var pool: CVPixelBufferPool?
    private var poolSize = CGSize.zero

    // Only touched on videoQueue
    private var proc = StreamSettings()
    private var lastInfo = ""
    private var framesThisWindow = 0
    private var windowStart = CACurrentMediaTime()
    private var started = false
    // Segmentation runs on its own queue so it never holds up the camera (videoQueue only)
    private var hfov: Float = 0  // horizontal field of view of the active camera format (degrees)
    private var segBusy = false
    private var latestMask: CVPixelBuffer?

    override init() {
        super.init()
        segmentation.outputPixelFormat = kCVPixelFormatType_OneComponent8
        segmentation.qualityLevel = .balanced

        encoder.onFrame = { [weak self] data, key, ts in
            self?.server.sendFrame(data, keyframe: key, timestampUs: ts)
        }
        server.onClientChange = { [weak self] connected, description in
            guard let self else { return }
            DispatchQueue.main.async {
                self.clientConnected = connected
                self.clientDescription = description
                if !connected { self.sentFps = 0 }
            }
            if connected {
                self.videoQueue.async {
                    self.lastInfo = ""
                    self.encoder.requestKeyframe()
                }
            }
        }
        server.onKeyframeRequest = { [weak self] in
            self?.videoQueue.async { self?.encoder.requestKeyframe() }
        }
        server.onSettings = { [weak self] data in
            guard let remote = try? JSONDecoder().decode(RemoteSettings.self, from: data) else { return }
            DispatchQueue.main.async {
                guard let self else { return }
                let updated = remote.applied(to: self.settings)
                if updated != self.settings { self.settings = updated }
            }
        }
        // Coming back from an interruption (Trust prompt, Control Centre, lock screen): fresh encoder + camera.
        NotificationCenter.default.addObserver(forName: UIApplication.didBecomeActiveNotification, object: nil, queue: nil) { [weak self] _ in
            guard let self, self.started else { return }
            self.videoQueue.async { self.encoder.invalidate() }
            self.sessionQueue.async { if !self.session.isRunning { self.session.startRunning() } }
        }
    }

    func start() {
        if started { return }
        started = true
        server.start()
        let initial = settings
        AVCaptureDevice.requestAccess(for: .video) { granted in
            guard granted else {
                DispatchQueue.main.async { self.cameraError = "Camera access is off. Turn it on in Settings > MRC+." }
                return
            }
            self.sessionQueue.async {
                self.configureSession(initial)
                if !self.session.isRunning { self.session.startRunning() }
            }
        }
    }

    /// Rotate the sent video to match how the phone is held (0 or 180 degrees).
    private var outputAngle: CGFloat?

    func setOutputAngle(_ angle: CGFloat) {
        sessionQueue.async {
            self.outputAngle = angle
            if let c = self.videoOutput.connection(with: .video), c.isVideoRotationAngleSupported(angle), c.videoRotationAngle != angle {
                c.videoRotationAngle = angle
            }
        }
    }

    private func apply(_ s: StreamSettings, old: StreamSettings) {
        videoQueue.async {
            self.proc = s
            self.encoder.setBitrate(Int(s.bitrateMbps * 1_000_000))
            if !s.removeOnPhone { self.latestMask = nil }
        }
        segQueue.async {
            self.segmentation.qualityLevel = s.quality == .fast ? .fast : .balanced
        }
        if s.resolution != old.resolution || s.fps != old.fps || s.lens != old.lens {
            sessionQueue.async { self.configureSession(s) }
        }
    }

    private func configureSession(_ s: StreamSettings) {
        session.beginConfiguration()
        defer { session.commitConfiguration() }

        let wantType: AVCaptureDevice.DeviceType = s.lens == "0.5x" ? .builtInUltraWideCamera : .builtInWideAngleCamera
        let current = (session.inputs.first as? AVCaptureDeviceInput)?.device
        if current?.deviceType != wantType {
            let device = AVCaptureDevice.default(wantType, for: .video, position: .back)
                ?? AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back)
            if let device, device != current, let input = try? AVCaptureDeviceInput(device: device) {
                for old in session.inputs { session.removeInput(old) }
                if session.canAddInput(input) { session.addInput(input) }
                if s.lens == "0.5x" && device.deviceType != .builtInUltraWideCamera {
                    DispatchQueue.main.async { self.cameraError = "This iPhone has no 0.5x camera." }
                } else {
                    DispatchQueue.main.async { self.cameraError = nil }
                }
            } else if current == nil {
                DispatchQueue.main.async { self.cameraError = "Could not open the back camera." }
                return
            }
        }
        if session.outputs.isEmpty {
            videoOutput.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            videoOutput.alwaysDiscardsLateVideoFrames = true
            videoOutput.setSampleBufferDelegate(self, queue: videoQueue)
            if session.canAddOutput(videoOutput) { session.addOutput(videoOutput) }
        }
        guard let device = (session.inputs.first as? AVCaptureDeviceInput)?.device else { return }

        let target = s.resolution.size
        let fps = Double(s.fps)
        let candidates = device.formats.filter { f in
            let d = CMVideoFormatDescriptionGetDimensions(f.formatDescription)
            return d.width == target.width && d.height == target.height &&
                f.videoSupportedFrameRateRanges.contains { $0.maxFrameRate >= fps }
        }
        let format = candidates.first { !$0.isVideoHDRSupported } ?? candidates.first

        if let format {
            session.sessionPreset = .inputPriority
            do {
                try device.lockForConfiguration()
                device.activeFormat = format
                let duration = CMTime(value: 1, timescale: CMTimeScale(s.fps))
                device.activeVideoMinFrameDuration = duration
                device.activeVideoMaxFrameDuration = duration
                device.unlockForConfiguration()
            } catch {}
        } else {
            session.sessionPreset = s.resolution == .hd1080 ? .hd1920x1080 : .hd1280x720
        }

        if let c = videoOutput.connection(with: .video) {
            if c.isVideoStabilizationSupported { c.preferredVideoStabilizationMode = .off }
            if let a = outputAngle, c.isVideoRotationAngleSupported(a) { c.videoRotationAngle = a }
        }
        let fov = device.activeFormat.videoFieldOfView
        videoQueue.async { self.hfov = fov }
    }

    // MARK: - Frames

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard server.hasClient, let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let s = proc
        let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        let w = CVPixelBufferGetWidth(pixelBuffer)
        let h = CVPixelBufferGetHeight(pixelBuffer)

        // Start a new cut-out when the previous one is done; every frame uses the latest finished mask.
        if s.removeOnPhone && !segBusy {
            segBusy = true
            segQueue.async {
                try? self.sequenceHandler.perform([self.segmentation], on: pixelBuffer, orientation: .up)
                let mask = self.segmentation.results?.first?.pixelBuffer
                self.videoQueue.async {
                    if self.proc.removeOnPhone { self.latestMask = mask }
                    self.segBusy = false
                }
            }
        }
        let mask = s.removeOnPhone ? latestMask : nil

        let outWidth = s.removeOnPhone ? w * 2 : w
        let info = "{\"width\":\(outWidth),\"height\":\(h),\"packed\":\(s.removeOnPhone),\"fps\":\(s.fps),\"hfov\":\(hfov),\"codec\":\"h264\"}"
        if info != lastInfo {
            lastInfo = info
            server.sendInfo(info)
            encoder.requestKeyframe()
        }

        var frame = pixelBuffer
        if s.removeOnPhone || s.flip {
            guard let rendered = render(color: pixelBuffer, mask: mask, packed: s.removeOnPhone, flip: s.flip, width: w, height: h) else { return }
            frame = rendered
        }
        encoder.encode(frame, pts: pts, fps: s.fps)

        framesThisWindow += 1
        let now = CACurrentMediaTime()
        if now - windowStart >= 1 {
            let fps = Int(Double(framesThisWindow) / (now - windowStart) + 0.5)
            framesThisWindow = 0
            windowStart = now
            DispatchQueue.main.async { self.sentFps = fps }
        }
    }

    private func atOrigin(_ image: CIImage) -> CIImage {
        image.transformed(by: CGAffineTransform(translationX: -image.extent.origin.x, y: -image.extent.origin.y))
    }

    /// Packed layout: left half = camera colour, right half = person mask (white = person).
    private func render(color: CVPixelBuffer, mask: CVPixelBuffer?, packed: Bool, flip: Bool, width w: Int, height h: Int) -> CVPixelBuffer? {
        let outSize = CGSize(width: packed ? w * 2 : w, height: h)
        if pool == nil || poolSize != outSize {
            pool = makePool(outSize)
            poolSize = outSize
        }
        guard let pool else { return nil }
        var outBuffer: CVPixelBuffer?
        CVPixelBufferPoolCreatePixelBuffer(nil, pool, &outBuffer)
        guard let outBuffer else { return nil }

        let frameRect = CGRect(x: 0, y: 0, width: w, height: h)
        var image = CIImage(cvPixelBuffer: color)
        if flip { image = atOrigin(image.oriented(.down)) }

        if packed {
            var m: CIImage
            if let mask {
                m = CIImage(cvPixelBuffer: mask)
                m = m.transformed(by: CGAffineTransform(scaleX: CGFloat(w) / m.extent.width, y: CGFloat(h) / m.extent.height))
                m = m.applyingFilter("CIColorMatrix", parameters: [
                    "inputRVector": CIVector(x: 1, y: 0, z: 0, w: 0),
                    "inputGVector": CIVector(x: 1, y: 0, z: 0, w: 0),
                    "inputBVector": CIVector(x: 1, y: 0, z: 0, w: 0),
                    "inputAVector": CIVector(x: 0, y: 0, z: 0, w: 1),
                ])
                if flip { m = atOrigin(m.oriented(.down)) }
                m = m.cropped(to: frameRect)
            } else {
                m = CIImage(color: .black).cropped(to: frameRect)
            }
            m = m.transformed(by: CGAffineTransform(translationX: CGFloat(w), y: 0))
            image = m.composited(over: image)
        }

        ciContext.render(image, to: outBuffer, bounds: CGRect(origin: .zero, size: outSize), colorSpace: nil)
        return outBuffer
    }

    private func makePool(_ size: CGSize) -> CVPixelBufferPool? {
        let attrs: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
            kCVPixelBufferWidthKey as String: Int(size.width),
            kCVPixelBufferHeightKey as String: Int(size.height),
            kCVPixelBufferIOSurfacePropertiesKey as String: [String: Any](),
            kCVPixelBufferMetalCompatibilityKey as String: true,
        ]
        var p: CVPixelBufferPool?
        CVPixelBufferPoolCreate(nil, nil, attrs as CFDictionary, &p)
        return p
    }
}
