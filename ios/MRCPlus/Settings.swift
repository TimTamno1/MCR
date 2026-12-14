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
}
