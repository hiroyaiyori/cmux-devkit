import CryptoKit
import Foundation

/// A workspace binding is installed locally by container-links after an authenticated SSH setup.
/// Only a short-lived signature for the paths at the clicked cell is sent to the remote browser.
struct WorkspacePathPreview: Decodable {
    let host: String
    let root: String
    let port: Int
    private let key: String

    static func load(workspace: UUID, destination: String,
                     home: URL = FileManager.default.homeDirectoryForCurrentUser) -> Self? {
        let name = workspace.uuidString.replacingOccurrences(of: "-", with: "").lowercased()
        let file = home
            .appendingPathComponent("Library/Application Support/cmux-devkit/container-clicks")
            .appendingPathComponent(name + ".json")
        guard let data = try? Data(contentsOf: file),
              let binding = try? JSONDecoder().decode(Self.self, from: data),
              binding.host == destination, binding.root.hasPrefix("/"),
              (1...65535).contains(binding.port) else { return nil }
        return binding
    }

    func url(workspace: UUID, paths: [String], now: Date = Date()) -> URL? {
        let types = ["md", "markdown", "txt", "log", "png", "jpg", "jpeg", "webp", "gif",
                     "avif", "bmp", "mp4", "mov", "m4v", "webm", "mp3", "m4a", "wav", "pdf"]
        let paths = paths.filter { path in
            let ext = (path as NSString).pathExtension.lowercased()
            return path.hasPrefix("/") && path.utf8.count <= 4096
                && (ext.isEmpty || path.hasSuffix("/") || types.contains(ext))
        }
        guard !paths.isEmpty, paths.count <= 12 else { return nil }
        let hex = Array(key.utf8)
        guard hex.count == 64 else { return nil }
        var bytes = Data()
        for index in stride(from: 0, to: hex.count, by: 2) {
            let pair = String(decoding: hex[index...index + 1], as: UTF8.self)
            guard let byte = UInt8(pair, radix: 16) else { return nil }
            bytes.append(byte)
        }
        struct Ticket: Encodable {
            let expires: Int
            let paths: [String]
        }
        let ticket = Ticket(expires: Int(now.timeIntervalSince1970) + 120, paths: paths)
        guard let data = try? JSONEncoder().encode(ticket) else { return nil }
        let payload = data.base64EncodedString().replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "")
        guard payload.utf8.count <= 32768 else { return nil }
        let signature = HMAC<SHA256>.authenticationCode(for: Data(payload.utf8), using: SymmetricKey(data: bytes))
            .map { String(format: "%02x", $0) }.joined()
        let name = workspace.uuidString.replacingOccurrences(of: "-", with: "").lowercased()
        return URL(string: "http://localhost:\(port)/open/v1/\(name)/\(payload)/\(signature)")
    }
}
