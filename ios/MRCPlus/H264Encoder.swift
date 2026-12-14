import CoreMedia
import Foundation
import VideoToolbox

/// Low-latency hardware H.264 encoder. Emits Annex-B frames (start codes, SPS/PPS before every keyframe).
/// All methods except the output callback are called on the pipeline's video queue.
final class H264Encoder {
    var onFrame: ((Data, Bool, UInt64) -> Void)?

    private var session: VTCompressionSession?
    private var width = 0
    private var height = 0
    private var fps = 30
    private var bitrate = 12_000_000
    private var forceKey = true
    /// Set when iOS kills the hardware encoder (app interrupted, phone locked...): rebuilt on the next frame.
    private var broken = false
    private static let startCode: [UInt8] = [0, 0, 0, 1]

    func requestKeyframe() { forceKey = true }

    /// Throw the encoder away; a fresh one is made on the next frame.
    func invalidate() { broken = true }

    func setBitrate(_ bps: Int) {
        bitrate = bps
        if let s = session { applyRate(s) }
    }

    func encode(_ pixelBuffer: CVPixelBuffer, pts: CMTime, fps: Int) {
        let w = CVPixelBufferGetWidth(pixelBuffer)
        let h = CVPixelBufferGetHeight(pixelBuffer)
        if session == nil || broken || w != width || h != height || fps != self.fps {
            broken = false
            reset(width: w, height: h, fps: fps)
        }
        guard let session else { return }
        var props: CFDictionary?
        if forceKey {
            props = [kVTEncodeFrameOptionKey_ForceKeyFrame as String: true] as CFDictionary
            forceKey = false
        }
        let status = VTCompressionSessionEncodeFrame(session, imageBuffer: pixelBuffer, presentationTimeStamp: pts,
                                                     duration: .invalid, frameProperties: props, infoFlagsOut: nil) { [weak self] status, _, sampleBuffer in
            guard status == noErr, let sampleBuffer else {
                if status != noErr { self?.broken = true }
                return
            }
            self?.emit(sampleBuffer)
        }
        if status != noErr { broken = true }
    }

    private func reset(width w: Int, height h: Int, fps: Int) {
        if let old = session {
            VTCompressionSessionCompleteFrames(old, untilPresentationTimeStamp: .invalid)
            VTCompressionSessionInvalidate(old)
        }
        session = nil
        width = w
        height = h
        self.fps = fps

        var created: VTCompressionSession?
        let lowLatency = [kVTVideoEncoderSpecification_EnableLowLatencyRateControl as String: true] as CFDictionary
        var status = VTCompressionSessionCreate(allocator: nil, width: Int32(w), height: Int32(h),
                                                codecType: kCMVideoCodecType_H264, encoderSpecification: lowLatency,
                                                imageBufferAttributes: nil, compressedDataAllocator: nil,
                                                outputCallback: nil, refcon: nil, compressionSessionOut: &created)
        if status != noErr || created == nil {
            status = VTCompressionSessionCreate(allocator: nil, width: Int32(w), height: Int32(h),
                                                codecType: kCMVideoCodecType_H264, encoderSpecification: nil,
                                                imageBufferAttributes: nil, compressedDataAllocator: nil,
                                                outputCallback: nil, refcon: nil, compressionSessionOut: &created)
        }
        guard status == noErr, let s = created else { return }

        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_ProfileLevel, value: kVTProfileLevel_H264_High_AutoLevel)
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_MaxKeyFrameInterval, value: NSNumber(value: fps * 2))
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_ExpectedFrameRate, value: NSNumber(value: fps))
        applyRate(s)
        VTCompressionSessionPrepareToEncodeFrames(s)
        session = s
        forceKey = true
    }

    private func applyRate(_ s: VTCompressionSession) {
        VTSessionSetProperty(s, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: bitrate))
    }

    private func emit(_ sampleBuffer: CMSampleBuffer) {
        guard let block = CMSampleBufferGetDataBuffer(sampleBuffer) else { return }

        var isKey = true
        if let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[CFString: Any]],
           let first = attachments.first {
            isKey = !((first[kCMSampleAttachmentKey_NotSync] as? Bool) ?? false)
        }

        var out = Data()
        if isKey, let format = CMSampleBufferGetFormatDescription(sampleBuffer) {
            var count = 0
            CMVideoFormatDescriptionGetH264ParameterSetAtIndex(format, parameterSetIndex: 0, parameterSetPointerOut: nil,
                                                               parameterSetSizeOut: nil, parameterSetCountOut: &count,
                                                               nalUnitHeaderLengthOut: nil)
            for i in 0..<count {
                var pointer: UnsafePointer<UInt8>?
                var size = 0
                let st = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(format, parameterSetIndex: i,
                                                                            parameterSetPointerOut: &pointer,
                                                                            parameterSetSizeOut: &size,
                                                                            parameterSetCountOut: nil,
                                                                            nalUnitHeaderLengthOut: nil)
                if st == noErr, let pointer {
                    out.append(contentsOf: Self.startCode)
                    out.append(pointer, count: size)
                }
            }
        }

        let length = CMBlockBufferGetDataLength(block)
        var raw = [UInt8](repeating: 0, count: length)
        guard CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: length, destination: &raw) == kCMBlockBufferNoErr else { return }

        // AVCC (4-byte big-endian lengths) -> Annex-B
        var offset = 0
        while offset + 4 <= length {
            let n = Int(raw[offset]) << 24 | Int(raw[offset + 1]) << 16 | Int(raw[offset + 2]) << 8 | Int(raw[offset + 3])
            offset += 4
            guard n > 0, offset + n <= length else { break }
            out.append(contentsOf: Self.startCode)
            out.append(contentsOf: raw[offset..<(offset + n)])
            offset += n
        }

        let pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        let micros = pts.isValid ? UInt64(max(0, CMTimeGetSeconds(pts) * 1_000_000)) : 0
        onFrame?(out, isKey, micros)
    }
}
