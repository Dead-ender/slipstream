// swift bench/mux.swift silent.mp4 out.mp4 sound.aiff@seconds ...
// Lays sound files over a video. AVFoundation ships with macOS, so ffmpeg is not needed.
import AVFoundation

let args = CommandLine.arguments
let video = AVURLAsset(url: URL(fileURLWithPath: args[1]))
let out = URL(fileURLWithPath: args[2])
try? FileManager.default.removeItem(at: out)
let mix = AVMutableComposition()
let picture = mix.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid)!
let length = try await video.load(.duration)
try picture.insertTimeRange(
    CMTimeRange(start: .zero, duration: length), of: try await video.loadTracks(withMediaType: .video)[0], at: .zero)
let voice = mix.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid)!
for item in args.dropFirst(3) {
    let parts = item.split(separator: "@")
    let sound = AVURLAsset(url: URL(fileURLWithPath: String(parts[0])))
    let range = CMTimeRange(start: .zero, duration: try await sound.load(.duration))
    let at = CMTime(seconds: Double(parts[1])!, preferredTimescale: 600)
    try voice.insertTimeRange(range, of: try await sound.loadTracks(withMediaType: .audio)[0], at: at)
}
let export = AVAssetExportSession(asset: mix, presetName: AVAssetExportPresetHighestQuality)!
try await export.export(to: out, as: .mp4)
print(out.path)
