import Foundation

enum Resolution: String, CaseIterable, Identifiable {
    case hd720 = "720p"
    case hd1080 = "1080p"
    var id: String { rawValue }
    var size: (width: Int32, height: Int32) { self == .hd1080 ? (1920, 1080) : (1280, 720) }
}

enum MaskQuality: String, CaseIterable, Identifiable {
    case fast = "Fast"
    case balanced = "Balanced"
    var id: String { rawValue }
}

struct StreamSettings: Equatable {
    /// true: the phone cuts the person out and sends [colour | mask] side by side.
    /// false: plain camera video, the PC does the background removal.
    var removeOnPhone = true
    var quality: MaskQuality = .balanced
    var resolution: Resolution = .hd720
    var fps = 30
    var bitrateMbps: Double = 12
    /// Extra 180 degree flip, for upside-down phone mounts.
    var flip = false
    /// "1x" = main camera, "0.5x" = ultra wide.
    var lens = "1x"
}

/// Settings sent by the MRC+ PC app (all fields optional; missing ones are left as they are).
struct RemoteSettings: Decodable {
    var removeOnPhone: Bool?
    var quality: String?
    var resolution: String?
    var fps: Int?
    var bitrateMbps: Double?
    var flip: Bool?
    var lens: String?

    func applied(to s: StreamSettings) -> StreamSettings {
        var s = s
        if let v = removeOnPhone { s.removeOnPhone = v }
        if let v = quality, let q = MaskQuality(rawValue: v) { s.quality = q }
        if let v = resolution, let r = Resolution(rawValue: v) { s.resolution = r }
        if let v = fps, v == 30 || v == 60 { s.fps = v }
        if let v = bitrateMbps { s.bitrateMbps = min(60, max(2, v)) }
        if let v = flip { s.flip = v }
        if let v = lens, v == "1x" || v == "0.5x" { s.lens = v }
        return s
    }
}