// Buddy Audio: takes the Spotify app's sound on this Mac and hands it to Buddy, which plays it on the radio.
// (Dec 2026: Spotify stopped giving song keys to librespot for newer accounts, so the real Spotify app plays.)
//
// It uses macOS's own "process tap" (macOS 26+), by bundle ID, muted: Spotify's sound goes to Buddy instead of the
// Mac's speakers, from the moment Spotify starts (even before it plays anything). Nothing else on the Mac is touched.
// macOS asks once whether "Buddy Audio" may capture audio from other apps; until you allow it, it gets silence.
//
// Usage: "Buddy Audio" --port 8771  (Buddy listens on 127.0.0.1:8771)
// It sends one JSON line {"rate": 48000, "channels": 2, "format": "f32"}, then raw float32 interleaved sound.
// It reconnects if Buddy restarts, and quits after a minute with no Buddy to talk to.
// Built by buddy/spotify_speaker.py with swiftc into data/audiotap/Buddy Audio.app.

import CoreAudio
import Foundation

let bundleIDs = ["com.spotify.client", "com.spotify.client.helper"]
var port: UInt16 = 8771
if let i = CommandLine.arguments.firstIndex(of: "--port"), i + 1 < CommandLine.arguments.count,
   let p = UInt16(CommandLine.arguments[i + 1]) {
    port = p
}

func log(_ s: String) {
    FileHandle.standardError.write(("buddy-audio: " + s + "\n").data(using: .utf8)!)
}

func check(_ status: OSStatus, _ what: String) throws {
    if status != noErr { throw NSError(domain: "buddy-audio", code: Int(status), userInfo: [NSLocalizedDescriptionKey: "\(what) failed (\(status))"]) }
}

func defaultOutputUID() throws -> String {
    var addr = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDefaultSystemOutputDevice,
                                          mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var device = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    try check(AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &device), "output device")
    addr.mSelector = kAudioDevicePropertyDeviceUID
    var uid: Unmanaged<CFString>?
    size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    try check(AudioObjectGetPropertyData(device, &addr, 0, nil, &size, &uid), "output device UID")
    return uid!.takeRetainedValue() as String
}

// ---------- sending to Buddy ----------
final class Link {
    var fd: Int32 = -1
    var lastOK = Date()
    let queue = DispatchQueue(label: "buddy-audio.send")
    var header = ""

    func connect() -> Bool {
        let s = socket(AF_INET, SOCK_STREAM, 0)
        if s < 0 { return false }
        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = port.bigEndian
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let ok = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.connect(s, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
        }
        if ok != 0 { close(s); return false }
        var one: Int32 = 1
        setsockopt(s, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
        fd = s
        if !write(Data((header + "\n").utf8)) { return false }
        lastOK = Date()
        log("connected to Buddy on port \(port)")
        return true
    }

    func write(_ data: Data) -> Bool {
        if fd < 0 { return false }
        let n = data.withUnsafeBytes { Darwin.write(fd, $0.baseAddress, data.count) }
        if n != data.count { close(fd); fd = -1; return false }
        return true
    }

    func send(_ data: Data) {
        queue.async {
            if self.fd < 0 { return }
            if self.write(data) { self.lastOK = Date() }
        }
    }

    func keepAlive() {  // every second: reconnect if Buddy restarted; quit if it's been gone a minute
        queue.async {
            if self.fd >= 0 { return }
            if self.connect() { return }
            if Date().timeIntervalSince(self.lastOK) > 60 {
                log("no Buddy for a minute: quitting")
                exit(0)
            }
        }
    }
}

// ---------- the tap ----------
let link = Link()
var tapID = AudioObjectID(kAudioObjectUnknown)
var aggregateID = AudioObjectID(kAudioObjectUnknown)
var procID: AudioDeviceIOProcID?

func startTap() throws {
    let description = CATapDescription(stereoMixdownOfProcesses: [])
    description.bundleIDs = bundleIDs
    description.isProcessRestoreEnabled = true  // Spotify quits and comes back: still tapped (and muted)
    description.name = "Buddy Audio"
    description.uuid = UUID()
    description.isPrivate = true
    description.muteBehavior = .muted  // its sound goes to Buddy, not the Mac's speakers
    try check(AudioHardwareCreateProcessTap(description, &tapID), "process tap")

    var addr = AudioObjectPropertyAddress(mSelector: kAudioTapPropertyFormat, mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    var format = AudioStreamBasicDescription()
    var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
    try check(AudioObjectGetPropertyData(tapID, &addr, 0, nil, &size, &format), "tap format")
    let channels = Int(format.mChannelsPerFrame)
    link.header = "{\"rate\": \(Int(format.mSampleRate)), \"channels\": \(channels), \"format\": \"f32\"}"

    let outputUID = try defaultOutputUID()
    let aggregate: [String: Any] = [
        kAudioAggregateDeviceNameKey: "Buddy Audio",
        kAudioAggregateDeviceUIDKey: UUID().uuidString,
        kAudioAggregateDeviceMainSubDeviceKey: outputUID,
        kAudioAggregateDeviceIsPrivateKey: true,
        kAudioAggregateDeviceIsStackedKey: false,
        kAudioAggregateDeviceTapAutoStartKey: true,
        kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outputUID]],
        kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                           kAudioSubTapUIDKey: description.uuid.uuidString]],
    ]
    try check(AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggregateID), "aggregate device")
    try check(AudioDeviceCreateIOProcIDWithBlock(&procID, aggregateID, nil) { _, input, _, _, _ in
        let buffers = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: input))
        guard let first = buffers.first, let data = first.mData, first.mDataByteSize > 0 else { return }
        link.send(Data(bytes: data, count: Int(first.mDataByteSize)))
    }, "audio callback")
    try check(AudioDeviceStart(aggregateID, procID), "start")
    log("tapping \(bundleIDs.joined(separator: ", ")) at \(Int(format.mSampleRate)) Hz, \(channels) channels, muted on the Mac")
}

do {
    try startTap()
} catch {
    log("couldn't start: \(error.localizedDescription)")
    exit(1)
}
_ = link.connect()
Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { _ in link.keepAlive() }
RunLoop.main.run()
