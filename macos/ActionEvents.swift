import AppKit

// Remote commands arrive through an existing SSH identity. Only preview and graph
// can be dispatched, and the local CLI independently checks the workspace and host.
final class ActionEvents {
    let ui: FeedbackUI
    var task: Process?
    init(ui: FeedbackUI) { self.ui = ui }

    func start() {
        let worker = Bundle.main.resourceURL!.appendingPathComponent("devkit/signals.py")
        let child = Process()
        child.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        child.arguments = [worker.path]
        let pipe = Pipe()
        child.standardOutput = pipe
        child.standardError = FileHandle.nullDevice
        child.standardInput = FileHandle.nullDevice
        do { try child.run() } catch { return }
        task = child
        DispatchQueue.global(qos: .utility).async {
            var buffer = Data()
            while true {
                let data = pipe.fileHandleForReading.availableData
                if data.isEmpty { break }
                buffer.append(data)
                while let end = buffer.firstIndex(of: 10) {
                    let line = Data(buffer[..<end])
                    buffer.removeSubrange(...end)
                    guard let action = try? JSONDecoder().decode([String: String].self, from: line) else { continue }
                    DispatchQueue.main.async {
                        if let error = action["error"] { self.ui.show(.interrupted, error); return }
                        guard let workspace = action["workspace"] else { return }
                        if action["action"] == "preview" { self.ui.preview(action["path"], workspace: workspace) }
                        if action["action"] == "graph" {
                            self.ui.run(["--workspace", workspace, "graph"] + ((action["path"] ?? action["cwd"]).map { [$0] } ?? []))
                        }
                    }
                }
            }
        }
    }
    deinit { if task?.isRunning == true { task?.terminate() } }
}
