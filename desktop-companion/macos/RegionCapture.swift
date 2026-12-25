import AppKit
import CoreGraphics
import Foundation

enum RegionCapturePolicy {
    static func isSensitive(owner: String, title: String, bundleId: String) -> Bool {
        let haystack = "\(owner) \(title) \(bundleId)"
        let pattern = "1password|bitwarden|lastpass|dashlane|keepass|enpass|roboform|keeper|nordpass|keychain access|\\bpasswords\\b|密码管理|钥匙串"
        return haystack.range(of: pattern, options: [.regularExpression, .caseInsensitive]) != nil
            || bundleId.lowercased() == "com.apple.passwords"
            || bundleId.lowercased() == "com.apple.keychainaccess"
    }

    static func screencaptureArguments(path: String) -> [String] {
        ["-i", "-s", "-x", path]
    }

    static func makePrivateDirectory(in root: URL = FileManager.default.temporaryDirectory) throws -> URL {
        let directory = root.appendingPathComponent("octop-companion-capture-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        return directory
    }

    static func cleanup(_ directory: URL) {
        try? FileManager.default.removeItem(at: directory)
    }

    static func visibleSensitiveWindows() -> Bool {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return true
        }
        for window in info {
            let owner = window[kCGWindowOwnerName as String] as? String ?? ""
            let title = window[kCGWindowName as String] as? String ?? ""
            let pid = window[kCGWindowOwnerPID as String] as? pid_t ?? 0
            let bundle = NSRunningApplication(processIdentifier: pid)?.bundleIdentifier ?? ""
            let layer = window[kCGWindowLayer as String] as? Int ?? 0
            if layer == 0 && isSensitive(owner: owner, title: title, bundleId: bundle) {
                return true
            }
        }
        return false
    }
}

enum RegionCapture {
    @MainActor
    static func captureInteractive(hide: () -> Void, restore: () -> Void) async throws -> [String: Any] {
        if RegionCapturePolicy.visibleSensitiveWindows() {
            throw CompanionError.unavailable("检测到密码管理器等敏感窗口，已禁止截图。请先关闭或隐藏后再试。")
        }
        if !CGPreflightScreenCaptureAccess() {
            _ = CGRequestScreenCaptureAccess()
        }
        if !CGPreflightScreenCaptureAccess() {
            throw CompanionError.unavailable("需要屏幕录制权限才能框选截图。请在系统设置 → 隐私与安全性 → 屏幕录制中允许哆啦。")
        }
        let directory = try RegionCapturePolicy.makePrivateDirectory()
        defer { RegionCapturePolicy.cleanup(directory) }
        let file = directory.appendingPathComponent("region.png")
        hide()
        try await Task.sleep(nanoseconds: 180_000_000)
        defer { restore() }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
        process.arguments = RegionCapturePolicy.screencaptureArguments(path: file.path)
        try process.run()
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            process.terminationHandler = { _ in continuation.resume() }
        }
        if RegionCapturePolicy.visibleSensitiveWindows() {
            throw CompanionError.unavailable("检测到密码管理器等敏感窗口，已丢弃这次截图。")
        }
        guard process.terminationStatus == 0,
              FileManager.default.fileExists(atPath: file.path),
              let data = try? Data(contentsOf: file),
              data.count > 32,
              data.count <= 12 * 1024 * 1024
        else {
            return ["cancelled": true]
        }
        guard let image = NSImage(data: data),
              let tiff = image.tiffRepresentation,
              let bitmap = NSBitmapImageRep(data: tiff),
              let png = bitmap.representation(using: .png, properties: [:])
        else {
            throw CompanionError.unavailable("截图无法读取，请重试。")
        }
        return [
            "mimeType": "image/png",
            "base64": png.base64EncodedString(),
            "width": bitmap.pixelsWide,
            "height": bitmap.pixelsHigh,
        ]
    }
}
