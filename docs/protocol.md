# MRC+ phone → PC stream protocol (v1)

The phone app listens on **TCP port 28740**. The PC app connects:

- **USB cable:** through Apple's usbmux service (installed with iTunes / Apple Devices on Windows), which tunnels to port 28740 on the phone.
- **Wi-Fi:** directly to the phone's IP. The phone also advertises Bonjour service `_mrcplus._tcp`.

Only one PC at a time. A new connection replaces the old one.

## Phone → PC packets

All integers are little-endian.

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | magic `MRCP` |
| 4 | 1 | version (1) |
| 5 | 1 | type |
| 6 | 1 | flags (bit 0 = keyframe) |
| 7 | 1 | reserved |
| 8 | 8 | timestamp, microseconds (phone capture clock) |
| 16 | 4 | payload length |
| 20 | n | payload |

**type 1: stream info.** JSON is sent on connect and whenever the format changes:

```json
{"width":2560,"height":720,"packed":true,"fps":30,"codec":"h264"}
```

**type 2: video.** One H.264 access unit in Annex-B format (start codes). SPS and PPS are sent before every keyframe. No B-frames.

## Packed frames

When `packed` is true, the phone did the background removal. Each frame is twice as wide:

- **left half:** camera colour
- **right half:** person mask as greyscale (white = person, black = background)

To get the cut-out, use the right half's brightness as the alpha of the left half.

When `packed` is false, the frame is plain camera video and the PC does the background removal.

## PC → phone

The PC sends a single byte, `K` (0x4B), to ask for a keyframe, for example after a decode error. If the link falls behind, the phone drops frames until the next keyframe, so latency doesn't build up.
