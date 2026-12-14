import AVFoundation
import Cocoa

final class RoomHost: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let port = 18765
    private var server: Process?
    private var measurement: Process?
    private let tuneButton = NSButton(title: "Measure speaker timing…", target: nil, action: nil)
    private let tuningStatus = NSTextField(wrappingLabelWithString: "")
    private var roomURL: URL?
    private var pending = Data()
    private let status = NSTextField(labelWithString: "Choose a source and start the room.")
    private let certificate = NSTextField(wrappingLabelWithString: "")
    private let address = NSTextField(wrappingLabelWithString: "")
    private let copyButton = NSButton(title: "Copy friends’ link", target: nil, action: nil)
    private let listenButton = NSButton(title: "Open this Mac’s speaker", target: nil, action: nil)
    private let switchButton = NSButton(title: "Start room", target: nil, action: nil)
    private var window: NSWindow!

    func applicationDidFinishLaunching(_ notification: Notification) {
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 600, height: 360), styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        window.title = "Mac Room Audio"
        window.delegate = self
        let heading = NSTextField(labelWithString: "Mac Room Audio")
        heading.font = .systemFont(ofSize: 25, weight: .semibold)
        let instructions = NSTextField(wrappingLabelWithString: "Use the click track to test timing. Share only audio you have permission to play for everyone in the room.")
        address.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
        address.isSelectable = true
        certificate.font = .systemFont(ofSize: 11)
        certificate.textColor = .secondaryLabelColor
        certificate.isSelectable = true
        certificate.maximumNumberOfLines = 3
        tuningStatus.font = .systemFont(ofSize: 12)
        tuningStatus.maximumNumberOfLines = 3
        tuningStatus.isSelectable = true
        status.font = .systemFont(ofSize: 13, weight: .medium)
        for (button, action) in [(copyButton, #selector(copyLink)), (listenButton, #selector(openLocal)), (switchButton, #selector(toggle)), (tuneButton, #selector(chooseMeasurementMic))] {
            button.target = self
            button.action = action
            button.bezelStyle = .rounded
        }
        let actions = NSStackView(views: [listenButton, copyButton, switchButton])
        actions.spacing = 8
        let stack = NSStackView(views: [heading, instructions, address, actions, status, tuneButton, tuningStatus, certificate])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 13
        stack.translatesAutoresizingMaskIntoConstraints = false
        let content = window.contentView!
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 24),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -24),
            stack.centerYAnchor.constraint(equalTo: content.centerYAnchor)
        ])
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        setLinks(false)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ notification: Notification) { stopRoom() }
    @objc private func copyLink() {
        guard let roomURL else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(roomURL.absoluteString, forType: .string)
    }
    @objc private func openLocal() {
        guard let roomURL, var parts = URLComponents(url: roomURL, resolvingAgainstBaseURL: false) else { return }
        parts.host = "127.0.0.1"
        parts.scheme = "http"
        if let url = parts.url { NSWorkspace.shared.open(url) }
    }
    @objc private func toggle() {
        if server?.isRunning == true { stopRoom(); return }
        let alert = NSAlert()
        alert.messageText = "Choose a room source"
        alert.informativeText = "This opens a room on your network. Anyone with the room link can listen. For app audio, choose a running player and use a different app for the speaker tab."
        alert.addButton(withTitle: "Play demo clicks")
        alert.addButton(withTitle: "Choose app…")
        alert.addButton(withTitle: "Cancel")
        switch alert.runModal() {
        case .alertFirstButtonReturn:
            startRoom(sourceID: nil)
        case .alertSecondButtonReturn:
            var seen = Set<String>()
            let sources = NSWorkspace.shared.runningApplications.compactMap { app -> (String, String)? in
                guard app.activationPolicy == .regular, let name = app.localizedName,
                      let id = app.bundleIdentifier, id != Bundle.main.bundleIdentifier,
                      seen.insert(id).inserted else { return nil }
                return (name, id)
            }.sorted { $0.0.localizedCaseInsensitiveCompare($1.0) == .orderedAscending }
            guard !sources.isEmpty else {
                status.stringValue = "Open a player first and start playback."
                return
            }
            let selector = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 360, height: 28))
            selector.addItem(withTitle: "Choose a running app…")
            for (name, id) in sources {
                selector.addItem(withTitle: "\(name) (\(id))")
                selector.lastItem?.representedObject = id
            }
            let choice = NSAlert()
            choice.messageText = "Share this app’s output?"
            choice.informativeText = "All audio from this app can be heard by connected speakers. Start playback before joining."
            choice.accessoryView = selector
            choice.addButton(withTitle: "Start sharing")
            choice.addButton(withTitle: "Cancel")
            guard choice.runModal() == .alertFirstButtonReturn,
                  let chosenID = selector.selectedItem?.representedObject as? String else { return }
            startRoom(sourceID: chosenID)
        default:
            return
        }
    }
    @objc private func chooseMeasurementMic() {
        guard measurement == nil, roomURL != nil else { return }
        let devices = AVCaptureDevice.DiscoverySession(deviceTypes: [.microphone, .external], mediaType: .audio, position: .unspecified).devices
        let names = devices.map(\.localizedName)
        guard !names.isEmpty else {
            tuningStatus.stringValue = "Connect a microphone at the listening position and try again."
            return
        }
        let selector = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 330, height: 28))
        selector.addItems(withTitles: names)
        let alert = NSAlert()
        alert.messageText = "Measure at the listening position"
        alert.informativeText = "Set the three roles in the host speaker tab. Place the selected microphone where you listen and keep the laptops still for both tone sequences."
        alert.accessoryView = selector
        alert.addButton(withTitle: "Measure and verify")
        alert.addButton(withTitle: "Cancel")
        alert.beginSheetModal(for: window) { [weak self] answer in
            if answer == .alertFirstButtonReturn, let mic = selector.titleOfSelectedItem { self?.runMeasurement(mic: mic) }
        }
    }

    private func runMeasurement(mic: String) {
        guard let roomURL, var parts = URLComponents(url: roomURL, resolvingAgainstBaseURL: false),
              let script = Bundle.main.url(forResource: "measure_room", withExtension: "py") else { return }
        parts.scheme = "http"
        parts.host = "127.0.0.1"
        guard let local = parts.url else { return }
        let process = Process()
        // Optional virtual environment for NumPy and SciPy.
        let python = ProcessInfo.processInfo.environment["MAC_ROOM_PYTHON"] ?? "/usr/bin/python3"
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-u", script.path, local.absoluteString, "--input", mic, "--apply"]
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + (environment["PATH"] ?? "/usr/bin:/bin")
        process.environment = environment
        let output = Pipe()
        process.standardOutput = output
        process.standardError = output
        // The CLI only prints per-speaker timing and a short report, never microphone samples.
        process.terminationHandler = { [weak self] child in
            let data = output.fileHandleForReading.readDataToEndOfFile()
            let text = String(decoding: data, as: UTF8.self)
            let summary = text.split(whereSeparator: \.isNewline).suffix(3).joined(separator: "\n")
            DispatchQueue.main.async {
                guard let self, self.measurement === child else { return }
                self.measurement = nil
                self.tuneButton.isEnabled = self.roomURL != nil
                self.tuningStatus.stringValue = summary.isEmpty ? "Measurement ended (exit \(child.terminationStatus))." : summary
                self.tuningStatus.toolTip = text
            }
        }
        do {
            measurement = process
            tuneButton.isEnabled = false
            tuningStatus.stringValue = "Measuring and checking the three speakers with \(mic)…"
            try process.run()
        } catch {
            measurement = nil
            tuneButton.isEnabled = true
            tuningStatus.stringValue = error.localizedDescription
        }
    }

    private func stopRoom() {
        if let measurement, measurement.isRunning { measurement.terminate() }
        measurement = nil
        tuningStatus.stringValue = ""
        if let server, server.isRunning { server.terminate(); server.waitUntilExit() }
        server = nil
        pending.removeAll()
        roomURL = nil
        address.stringValue = ""
        certificate.stringValue = ""
        status.stringValue = "Room closed."
        switchButton.title = "Start room"
        setLinks(false)
    }
    private func setLinks(_ enabled: Bool) {
        listenButton.isEnabled = enabled
        copyButton.isEnabled = enabled
        tuneButton.isEnabled = enabled && measurement == nil
    }
    private func startRoom(sourceID: String?) {
        guard let resources = Bundle.main.resourceURL, let executables = Bundle.main.executableURL?.deletingLastPathComponent() else { return }
        let token = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        let source = sourceID.map { ["--bundle-id", $0] } ?? ["--demo"]
        process.arguments = ["-u", resources.appendingPathComponent("room.py").path,
                             "--capture", executables.appendingPathComponent("AudioCapture").path,
                             "--host", "0.0.0.0", "--port", String(port)] + source
        var env = ProcessInfo.processInfo.environment
        env["ROOM_SESSION_ID"] = token
        process.environment = env
        process.currentDirectoryURL = resources
        let output = Pipe()
        process.standardOutput = output
        process.standardError = output
        pending.removeAll()
        setLinks(false)
        switchButton.title = "Stop room"
        status.stringValue = "Starting your room…"
        output.fileHandleForReading.readabilityHandler = { [weak self, weak process] handle in
            let bytes = handle.availableData
            if bytes.isEmpty { handle.readabilityHandler = nil; return }
            DispatchQueue.main.async {
                guard let self, let process, self.server === process else { return }
                self.pending.append(bytes)
                while let end = self.pending.firstIndex(of: 10) {
                    let line = String(decoding: self.pending[..<end], as: UTF8.self)
                    self.pending.removeSubrange(...end)
                    self.handle(line, token: token)
                }
            }
        }
        process.terminationHandler = { [weak self] child in
            DispatchQueue.main.async {
                guard let self, self.server === child else { return }
                self.server = nil
                self.setLinks(false)
                self.switchButton.title = "Start room"
                self.status.stringValue = "Room stopped (exit \(child.terminationStatus))."
            }
        }
        do { server = process; try process.run() }
        catch { server = nil; status.stringValue = error.localizedDescription; switchButton.title = "Start room" }
    }
    private func handle(_ line: String, token: String) {
        if line.hasPrefix("Room certificate SHA-256:") {
            certificate.stringValue = line
            return
        }
        if line.hasPrefix("Secure room link:"), let start = line.range(of: "https://"),
           let link = URL(string: String(line[start.lowerBound...])), link.pathComponents.contains(token),
           roomURL == nil {
            roomURL = link
            address.stringValue = link.absoluteString
            status.stringValue = "Room open. Join speakers on each device."
            setLinks(true)
        } else if line.hasPrefix("Speaker connected") || line.hasPrefix("Speaker disconnected") || line.hasPrefix("Playing") || line.hasPrefix("Streaming") || line.hasPrefix("Waiting for") || line.hasPrefix("Connect this Mac") {
            status.stringValue = String(line.prefix(125))
        } else if line.lowercased().contains("permission") || line.lowercased().contains("error") {
            status.stringValue = String(line.prefix(150))
        }
    }
}

let delegate = RoomHost()
let app = NSApplication.shared
app.setActivationPolicy(.regular)
app.delegate = delegate
app.run()
