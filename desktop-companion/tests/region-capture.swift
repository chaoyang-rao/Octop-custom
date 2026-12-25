import Foundation

@main
struct RegionCaptureCheck {
    static func main() throws {
        precondition(RegionCapturePolicy.isSensitive(owner: "1Password", title: "Login", bundleId: "com.1password.1password"))
        precondition(RegionCapturePolicy.isSensitive(owner: "Bitwarden", title: "", bundleId: "com.bitwarden.desktop"))
        precondition(!RegionCapturePolicy.isSensitive(owner: "Safari", title: "Octop", bundleId: "com.apple.Safari"))
        precondition(RegionCapturePolicy.screencaptureArguments(path: "/tmp/octop-companion-capture/shot.png") == ["-i", "-s", "-x", "/tmp/octop-companion-capture/shot.png"])

        let root = FileManager.default.temporaryDirectory.appendingPathComponent("octop-region-capture-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let session = try RegionCapturePolicy.makePrivateDirectory(in: root)
        let shot = session.appendingPathComponent("shot.png")
        try Data("partial".utf8).write(to: shot)
        RegionCapturePolicy.cleanup(session)
        precondition(!FileManager.default.fileExists(atPath: session.path), "cancel must remove the private capture directory")
        print("region_capture_policy=passed")
    }
}
