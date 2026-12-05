import AppKit
import CoreServices
import Darwin
import Foundation

enum Notice { case waiting, receiving, complete, interrupted }

struct Transfer {
    let inode: UInt64
    let start: Date
}

// The native preview creates a UUID.download before starting ssh, then renames
// it to the original filename only after the transfer succeeds.
final class PreviewWatch {
    let root: URL
    let report: (Notice, String) -> Void
    private let fm = FileManager.default
    private var stream: FSEventStreamRef?
    private var folders: [URL: DispatchSourceFileSystemObject] = [:]
    private var overflowScan: Timer?
    private var timer: Timer?
    private var active: [URL: Transfer] = [:]
    private var lastText = ""

    init(root: URL, report: @escaping (Notice, String) -> Void) {
        self.root = root.standardizedFileURL.resolvingSymlinksInPath()
        self.report = report
    }

    func start() -> Bool {
        do { try fm.createDirectory(at: root, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700]) }
        catch { return false }
        var context = FSEventStreamContext(version: 0, info: Unmanaged.passUnretained(self).toOpaque(),
                                           retain: nil, release: nil, copyDescription: nil)
        let flags = kFSEventStreamCreateFlagFileEvents | kFSEventStreamCreateFlagNoDefer | kFSEventStreamCreateFlagUseCFTypes
        guard let stream = FSEventStreamCreate(nil, { _, info, count, paths, flags, _ in
            guard let info else { return }
            let watch = Unmanaged<PreviewWatch>.fromOpaque(info).takeUnretainedValue()
            let names = unsafeBitCast(paths, to: NSArray.self) as! [String]
            var finals: [URL] = []
            for i in 0..<count {
                guard flags[i] & UInt32(kFSEventStreamEventFlagItemIsFile) != 0 else { continue }
                let url = URL(fileURLWithPath: names[i]).standardizedFileURL
                if url.pathExtension == "download", UUID(uuidString: url.deletingPathExtension().lastPathComponent) != nil {
                    watch.observe(url)
                } else if flags[i] & UInt32(kFSEventStreamEventFlagItemRenamed) != 0 {
                    finals.append(url)
                }
            }
            let wasActive = !watch.active.isEmpty
            watch.refresh()
            if !wasActive, let url = finals.last(where: { watch.fm.fileExists(atPath: $0.path) }) {
                watch.show(.complete, "転送完了  " + url.lastPathComponent)
            }
        }, &context, [root.path] as CFArray, FSEventStreamEventId(kFSEventStreamEventIdSinceNow),
            0.08, FSEventStreamCreateFlags(flags)) else { return watchDirectory(root, depth: 0) }
        FSEventStreamSetDispatchQueue(stream, .main)
        guard FSEventStreamStart(stream) else {
            FSEventStreamInvalidate(stream); FSEventStreamRelease(stream)
            return watchDirectory(root, depth: 0)
        }
        self.stream = stream
        return true
    }

    deinit {
        timer?.invalidate()
        overflowScan?.invalidate()
        for source in folders.values { source.cancel() }
        if let stream { FSEventStreamStop(stream); FSEventStreamInvalidate(stream); FSEventStreamRelease(stream) }
    }

    // kqueue also works when the system FSEvents service is unavailable.
    // cmux uses exactly two directory levels (connection and remote path).
    private func watchDirectory(_ url: URL, depth: Int) -> Bool {
        if folders[url] != nil { return true }
        if folders.count >= 100 {
            if overflowScan == nil {
                overflowScan = Timer.scheduledTimer(withTimeInterval: 0.35, repeats: true) { [weak self] _ in
                    guard let self, let paths = self.fm.enumerator(at: self.root, includingPropertiesForKeys: nil) else { return }
                    for case let path as URL in paths where self.isStaging(path) { self.observe(path) }
                    self.refresh()
                }
            }
            return true
        }
        let fd = open(url.path, O_EVTONLY)
        guard fd >= 0 else { return false }
        let src = DispatchSource.makeFileSystemObjectSource(fileDescriptor: fd,
            eventMask: [.write, .rename, .delete], queue: .main)
        src.setCancelHandler { close(fd) }
        src.setEventHandler { [weak self] in
            guard let self, let source = self.folders[url] else { return }
            if !source.data.intersection([.rename, .delete]).isEmpty {
                self.folders.removeValue(forKey: url)?.cancel()
            } else {
                self.scanDirectory(url, depth: depth)
            }
            self.refresh()
        }
        folders[url] = src
        src.resume()
        scanDirectory(url, depth: depth)
        return true
    }

    private func isStaging(_ url: URL) -> Bool {
        url.pathExtension == "download" && UUID(uuidString: url.deletingPathExtension().lastPathComponent) != nil
    }

    private func scanDirectory(_ url: URL, depth: Int) {
        guard let entries = try? fm.contentsOfDirectory(at: url, includingPropertiesForKeys: [.isDirectoryKey, .isSymbolicLinkKey]) else { return }
        for entry in entries {
            if depth == 2 {
                if isStaging(entry) { observe(entry) }
            } else if let properties = try? entry.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey]),
                      properties.isDirectory == true, properties.isSymbolicLink != true {
                _ = watchDirectory(entry, depth: depth + 1)
            }
        }
    }

    private func show(_ state: Notice, _ text: String) {
        guard text != lastText else { return }
        lastText = text
        report(state, text)
    }

    private func attributes(_ url: URL) -> (inode: UInt64, size: Int64)? {
        guard let a = try? fm.attributesOfItem(atPath: url.path),
              let inode = a[.systemFileNumber] as? NSNumber, let size = a[.size] as? NSNumber else { return nil }
        return (inode.uint64Value, size.int64Value)
    }

    private func observe(_ url: URL) {
        guard active[url] == nil, let file = attributes(url) else { return }
        active[url] = Transfer(inode: file.inode, start: Date())
        lastText = ""
        show(.waiting, "プレビューを読み込み中…")
        if timer == nil {
            timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in self?.refresh() }
        }
    }

    private func refresh() {
        guard !active.isEmpty else { return }
        var ended: (Notice, String)?
        var current: (Date, Int64)?
        for (url, transfer) in active.sorted(by: { $0.value.start < $1.value.start }) {
            if let file = attributes(url), file.inode == transfer.inode {
                current = (transfer.start, file.size)
                continue
            }
            active.removeValue(forKey: url)
            let dir = url.deletingLastPathComponent()
            let files = (try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)) ?? []
            if let result = files.first(where: { attributes($0)?.inode == transfer.inode }) {
                ended = (.complete, "転送完了  " + result.lastPathComponent)
            } else {
                ended = (.interrupted, "転送が中断されました")
            }
        }
        if let (_, bytes) = current {
            if bytes == 0 { show(.waiting, "プレビューを読み込み中…") }
            else { show(.receiving, "受信中  " + ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)) }
        } else {
            timer?.invalidate(); timer = nil
            if let (state, text) = ended { show(state, text) }
        }
    }
}

final class FeedbackUI: NSObject {
    let panel: NSPanel
    let label = NSTextField(labelWithString: "")
    let icon = NSImageView()
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    var hide: Timer?

    override init() {
        panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 294, height: 52),
                        styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        super.init()
        panel.level = .statusBar
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]
        panel.hidesOnDeactivate = false
        panel.ignoresMouseEvents = true
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        let background = NSVisualEffectView(frame: panel.contentView!.bounds)
        background.material = .popover
        background.state = .active
        background.wantsLayer = true
        background.layer?.cornerRadius = 12
        background.layer?.masksToBounds = true
        panel.contentView = background
        icon.frame = NSRect(x: 15, y: 16, width: 20, height: 20)
        label.frame = NSRect(x: 46, y: 15, width: 234, height: 21)
        label.font = .systemFont(ofSize: 14, weight: .medium)
        label.lineBreakMode = .byTruncatingMiddle
        background.addSubview(icon); background.addSubview(label)
        item.button?.image = NSImage(systemSymbolName: "arrow.down.circle", accessibilityDescription: "cmux プレビュー転送")
        item.button?.toolTip = "cmux プレビュー転送"
        let menu = NSMenu()
        menu.addItem(withTitle: "キャッシュでプレビュー…", action: #selector(promptPreview), keyEquivalent: "").target = self
        menu.addItem(withTitle: "再取得してプレビュー…", action: #selector(promptRefresh), keyEquivalent: "").target = self
        menu.addItem(withTitle: "Git Graph", action: #selector(graph), keyEquivalent: "").target = self
        menu.addItem(.separator())
        menu.addItem(withTitle: "終了", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q").target = NSApp
        item.menu = menu
    }

    private var worker: URL {
        Bundle.main.resourceURL!.appendingPathComponent("devkit/cli.py")
    }

    func run(_ args: [String], quiet: Bool = false) {
        if !quiet { show(.waiting, "確認中…") }
        let script = worker
        DispatchQueue.global(qos: .userInitiated).async {
            let task = Process()
            task.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            task.arguments = [script.path] + args
            let pipe = Pipe()
            task.standardOutput = pipe
            task.standardError = pipe
            do {
                try task.run()
                var last = ""
                var buffer = Data()
                while true {
                    let chunk = pipe.fileHandleForReading.availableData
                    if chunk.isEmpty { break }
                    buffer.append(chunk)
                    while let newline = buffer.firstIndex(of: 10) {
                        last = String(decoding: buffer[..<newline], as: UTF8.self)
                        buffer.removeSubrange(...newline)
                        if !quiet {
                            let line = last
                            DispatchQueue.main.async { self.show(.receiving, line) }
                        }
                    }
                }
                task.waitUntilExit()
                if !buffer.isEmpty { last = String(decoding: buffer, as: UTF8.self) }
                let message = last.isEmpty ? "コマンドを完了できませんでした" : last
                if !quiet {
                    let success = task.terminationStatus == 0
                    DispatchQueue.main.async {
                        self.show(success ? .complete : .interrupted, message)
                        if !success { self.item.button?.toolTip = message }
                    }
                }
            } catch {
                if !quiet { DispatchQueue.main.async { self.show(.interrupted, error.localizedDescription) } }
            }
        }
    }

    func preview(_ initial: String?, refresh: Bool = false, workspace: String? = nil) {
        var path = initial ?? ""
        if path.isEmpty {
            let dialog = NSAlert()
            dialog.messageText = "キャッシュでプレビュー"
            dialog.informativeText = "SSH 先の画像・動画・音声・PDF のパス"
            let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 400, height: 24))
            field.placeholderString = "/path/to/video.mp4"
            dialog.accessoryView = field
            dialog.addButton(withTitle: "開く")
            dialog.addButton(withTitle: "キャンセル")
            dialog.window.initialFirstResponder = field
            NSApp.activate(ignoringOtherApps: true)
            guard dialog.runModal() == .alertFirstButtonReturn else { return }
            path = field.stringValue
        }
        guard !path.isEmpty else { return }
        var args = workspace.map { ["--workspace", $0] } ?? []
        args += ["preview"]
        if refresh { args.append("--refresh") }
        run(args + ["--", path])
    }

    @objc func promptPreview() { preview(nil) }
    @objc func promptRefresh() { preview(nil, refresh: true) }
    @objc func graph() { run(["graph"]) }

    @objc func previewSelection(_ board: NSPasteboard, userData: String?, error: AutoreleasingUnsafeMutablePointer<NSString?>) {
        preview(board.string(forType: .string)?.trimmingCharacters(in: .whitespacesAndNewlines))
    }
    @objc func showGraph(_ board: NSPasteboard, userData: String?, error: AutoreleasingUnsafeMutablePointer<NSString?>) {
        graph()
    }

    func show(_ state: Notice, _ text: String) {
        hide?.invalidate()
        let symbol: String
        switch state {
        case .waiting: symbol = "hourglass"
        case .receiving: symbol = "arrow.down.circle"
        case .complete: symbol = "checkmark.circle"
        case .interrupted: symbol = "exclamationmark.circle"
        }
        label.stringValue = text
        icon.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)
        if !panel.isVisible, let screen = NSScreen.screens.first(where: { $0.frame.contains(NSEvent.mouseLocation) }) ?? NSScreen.main {
            let frame = screen.visibleFrame
            panel.setFrameTopLeftPoint(NSPoint(x: frame.maxX - panel.frame.width - 16, y: frame.maxY - 14))
        }
        panel.orderFrontRegardless()
        if state == .complete || state == .interrupted {
            hide = Timer.scheduledTimer(withTimeInterval: 2, repeats: false) { [weak self] _ in self?.panel.orderOut(nil) }
        }
    }
}

let args = CommandLine.arguments
if args.count == 2, args[1] == "--stop-running" {
    let running = NSRunningApplication.runningApplications(withBundleIdentifier: "io.github.hiroyaiyori.cmux-devkit")
        .filter { $0.processIdentifier != ProcessInfo.processInfo.processIdentifier }
    for other in running { _ = other.terminate() }
    let deadline = Date().addingTimeInterval(4)
    while running.contains(where: { !$0.isTerminated }), Date() < deadline {
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
    }
    for other in running where !other.isTerminated {
        // An accessory app can defer the macOS quit event while its path dialog
        // is open. Only signal our own, previously identified helper on upgrade.
        if let live = NSRunningApplication(processIdentifier: other.processIdentifier),
           live.bundleIdentifier == "io.github.hiroyaiyori.cmux-devkit" {
            _ = Darwin.kill(live.processIdentifier, SIGTERM)
        }
    }
    let grace = Date().addingTimeInterval(2)
    while running.contains(where: { !$0.isTerminated }), Date() < grace {
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
    }
    if running.contains(where: { !$0.isTerminated }) { exit(1) }
} else if args.count == 3, args[1] == "--test-watch" {
    let watch = PreviewWatch(root: URL(fileURLWithPath: args[2])) { _, message in print(message); fflush(stdout) }
    guard watch.start() else { exit(2) }
    print("READY"); fflush(stdout)
    withExtendedLifetime(watch) { RunLoop.main.run() }
} else {
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let ui = FeedbackUI()
    NSApp.servicesProvider = ui
    NSUpdateDynamicServices()
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("cmux-remote-terminal-previews")
    let watch = PreviewWatch(root: root, report: ui.show)
    let oldHelper = !NSRunningApplication.runningApplications(withBundleIdentifier: "local.cmux-preview-feedback").isEmpty
    if !oldHelper && !watch.start() {
        let alert = NSAlert()
        alert.messageText = "cmux の転送フォルダを監視できませんでした"
        alert.informativeText = root.path
        alert.runModal()
        exit(2)
    }
    ui.run(["clean", "--quiet"], quiet: true)
    let cleanup = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { _ in ui.run(["clean", "--quiet"], quiet: true) }
    let signals = ActionEvents(ui: ui)
    signals.start()
    withExtendedLifetime((ui, watch, cleanup, signals)) { app.run() }
}
