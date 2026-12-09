// kickagents.app: a small native macOS app for the bot that runs in the background.
//
// The bot itself stays a Python LaunchAgent (start.sh daemon); this app watches and controls
// it: status in the menu bar, Start / Stop / Restart, first-time setup (bot token check, QR
// code for pairing the phone), logs (tokens masked) and "Open at login". Telegram stays the
// place where you work with the agents.
//
// Built on the user's Mac by bin/build-macos-app.sh with the Command Line Tools (no Xcode, no
// Apple Developer account): an app built locally is not quarantined, so it opens normally.

import AppKit
import CoreImage
import CoreImage.CIFilterBuiltins
import ServiceManagement
import SwiftUI
import UserNotifications

// MARK: - The bot on disk

struct Install {
    let dir: URL

    static func locate() -> Install {
        let env = ProcessInfo.processInfo.environment
        if let d = env["KICKAGENTS_DIR"], !d.isEmpty { return Install(dir: URL(fileURLWithPath: d)) }
        if let d = Bundle.main.object(forInfoDictionaryKey: "KickagentsDir") as? String, !d.isEmpty {
            return Install(dir: URL(fileURLWithPath: d))
        }
        return Install(dir: FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("kickagents"))
    }

    var secrets: URL { dir.appendingPathComponent("secrets.env") }

    /// `export NAME="value"` lines of secrets.env (values are used only to decide state).
    func settings() -> [String: String] {
        guard let text = try? String(contentsOf: secrets, encoding: .utf8) else { return [:] }
        var out: [String: String] = [:]
        for raw in text.split(separator: "\n") {
            var line = raw.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix("#") || line.isEmpty { continue }
            if line.hasPrefix("export ") { line = String(line.dropFirst(7)) }
            guard let eq = line.firstIndex(of: "=") else { continue }
            let name = String(line[..<eq])
            var value = String(line[line.index(after: eq)...])
            if let hash = value.range(of: "  #") { value = String(value[..<hash.lowerBound]) }
            value = value.trimmingCharacters(in: CharacterSet(charactersIn: "\"' "))
            out[name] = value
        }
        return out
    }

    var label: String { settings()["TG_AGENT_LAUNCHD_LABEL"].flatMap { $0.isEmpty ? nil : $0 } ?? "com.local.telegram-agent-bot" }
}

/// Run a program, optionally feeding stdin (secrets go through stdin, never argv).
@discardableResult
func run(_ exe: String, _ args: [String], cwd: URL, stdin: String? = nil) -> (Int32, String) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: exe)
    p.arguments = args
    p.currentDirectoryURL = cwd
    var env = ProcessInfo.processInfo.environment
    env["PATH"] = (env["PATH"] ?? "") + ":/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"
    p.environment = env
    let out = Pipe()
    p.standardOutput = out
    p.standardError = out
    let input = Pipe()
    p.standardInput = input
    do { try p.run() } catch { return (127, "\(error)") }
    if let s = stdin { input.fileHandleForWriting.write(Data(s.utf8)) }
    try? input.fileHandleForWriting.close()
    let data = out.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    return (p.terminationStatus, String(decoding: data, as: UTF8.self))
}

/// Mask bot tokens and similar secrets before showing log text.
func redact(_ text: String) -> String {
    let patterns = [#"\d{6,12}:[A-Za-z0-9_-]{30,}"#, #"sk-[A-Za-z0-9_-]{20,}"#,
                    #"(?i)(bearer\s+)[A-Za-z0-9._-]{16,}"#]
    var s = text
    for p in patterns {
        s = s.replacingOccurrences(of: p, with: "***", options: .regularExpression)
    }
    return s
}

// MARK: - Model

enum BotState: Equatable { case running(Int), stopped, notInstalled }

final class BotModel: ObservableObject {
    let install = Install.locate()
    @Published var state: BotState = .stopped
    @Published var hasToken = false
    @Published var paired = false
    @Published var botUsername = ""
    @Published var pairingLink = ""
    @Published var busy = false
    @Published var note = ""
    @Published var logs = ""
    @Published var edition = ""
    private var timer: Timer?
    private var expectStop = false            // the owner pressed Stop: no "stopped" alert
    var onStateChange: ((BotState) -> Void)?

    init() {
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in self?.refresh() }
    }

    var python: String { FileManager.default.isExecutableFile(atPath: "/usr/bin/python3") ? "/usr/bin/python3" : "/usr/bin/env" }

    func helper(_ args: [String], stdin: String? = nil) -> (Int32, String) {
        let script = install.dir.appendingPathComponent("bin/setup_helper.py").path
        if python == "/usr/bin/env" { return run(python, ["python3", script] + args, cwd: install.dir, stdin: stdin) }
        return run(python, [script] + args, cwd: install.dir, stdin: stdin)
    }

    func refresh() {
        guard FileManager.default.fileExists(atPath: install.dir.appendingPathComponent("start.sh").path) else {
            state = .notInstalled
            return
        }
        let s = install.settings()
        hasToken = !(s["TG_BOT_TOKEN"] ?? "").isEmpty
        paired = !(s["TG_ALLOWED_USER_IDS"] ?? "").isEmpty
        let (_, out) = run("/bin/launchctl", ["print", "gui/\(getuid())/\(install.label)"], cwd: install.dir)
        let previous = state
        if out.contains("state = running"),
           let r = out.range(of: #"pid = (\d+)"#, options: .regularExpression) {
            let pid = Int(out[r].split(separator: " ").last ?? "0") ?? 0
            state = .running(pid)
            expectStop = false
        } else {
            state = .stopped
        }
        if case .running = previous, state == .stopped, !expectStop {
            notifyStopped()
        }
        if previous != state { onStateChange?(state) }
        if let log = try? String(contentsOf: install.dir.appendingPathComponent("launchd.out"), encoding: .utf8),
           let line = log.split(separator: "\n").last(where: { $0.contains("bot started (") }) {
            edition = line.contains("pro edition") ? "Pro" : "Free"
        }
    }

    /// The bot stopped without the owner asking (crash loop, killed): say so.
    func notifyStopped() {
        let center = UNUserNotificationCenter.current()
        center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
            guard granted else { return }
            let content = UNMutableNotificationContent()
            content.title = "kickagents stopped"
            content.body = "The bot is not running, so Telegram messages get no answer. Open kickagents to start it or read the log."
            center.add(UNNotificationRequest(identifier: "stopped", content: content, trigger: nil))
        }
    }

    func service(_ cmd: String) {
        if cmd == "stop" { expectStop = true }
        busy = true
        note = ""
        DispatchQueue.global().async {
            let (code, out) = run("/bin/bash", ["start.sh", cmd], cwd: self.install.dir)
            DispatchQueue.main.async {
                self.busy = false
                if code != 0 { self.note = redact(out).split(separator: "\n").suffix(3).joined(separator: "\n") }
                self.refresh()
            }
        }
    }

    /// Check the token with Telegram (getMe), save it, brand the bot, make a pairing code,
    /// start the background service and show the pairing link.
    func connect(token: String) {
        let token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !token.isEmpty else { return }
        busy = true
        note = "Checking the token with Telegram…"
        DispatchQueue.global().async {
            let (code, out) = self.helper(["bot-username"], stdin: token)
            let username = out.trimmingCharacters(in: .whitespacesAndNewlines)
            guard code == 0, !username.isEmpty else {
                DispatchQueue.main.async {
                    self.busy = false
                    self.note = code == 3 ? "Telegram is not reachable right now. Check the connection and try again."
                                          : "Telegram did not accept this token. Copy it again from @BotFather."
                }
                return
            }
            _ = self.helper(["set", "TG_BOT_TOKEN"], stdin: token)
            _ = self.helper(["brand"], stdin: token)
            var link = ""
            if self.install.settings()["TG_ALLOWED_USER_IDS"]?.isEmpty ?? true {
                var codeValue = self.install.settings()["TG_AGENT_SETUP_CODE"] ?? ""
                if codeValue.isEmpty {
                    codeValue = self.helper(["new-code"]).1.trimmingCharacters(in: .whitespacesAndNewlines)
                    _ = self.helper(["set", "TG_AGENT_SETUP_CODE"], stdin: codeValue)
                }
                link = "https://t.me/\(username)?start=\(codeValue)"
            }
            _ = self.helper(["set", "TG_AGENT_START_MODE"], stdin: "daemon")
            let (svc, svcOut) = run("/bin/bash", ["start.sh", "restart"], cwd: self.install.dir)
            DispatchQueue.main.async {
                self.busy = false
                self.botUsername = username
                self.pairingLink = link
                self.note = svc == 0 ? "Connected to @\(username)." : redact(svcOut)
                self.refresh()
            }
        }
    }

    func loadPairingLink() {
        let s = install.settings()
        guard let code = s["TG_AGENT_SETUP_CODE"], !code.isEmpty, (s["TG_ALLOWED_USER_IDS"] ?? "").isEmpty else {
            pairingLink = ""
            return
        }
        DispatchQueue.global().async {
            let (rc, out) = self.helper(["bot-username"], stdin: s["TG_BOT_TOKEN"] ?? "")
            let name = out.trimmingCharacters(in: .whitespacesAndNewlines)
            DispatchQueue.main.async {
                if rc == 0 && !name.isEmpty {
                    self.botUsername = name
                    self.pairingLink = "https://t.me/\(name)?start=\(code)"
                }
            }
        }
    }

    func loadLogs() {
        var parts: [String] = []
        for name in ["launchd.out", "launchd.err"] {
            let url = install.dir.appendingPathComponent(name)
            guard let h = try? FileHandle(forReadingFrom: url) else { continue }
            let size = (try? h.seekToEnd()) ?? 0
            try? h.seek(toOffset: size > 65536 ? size - 65536 : 0)
            let data = h.readDataToEndOfFile()
            try? h.close()
            parts.append("── \(name) ──\n" + String(decoding: data, as: UTF8.self))
        }
        logs = redact(parts.joined(separator: "\n\n"))
    }
}

// MARK: - Views

func qrImage(_ text: String) -> NSImage? {
    let filter = CIFilter.qrCodeGenerator()
    filter.message = Data(text.utf8)
    filter.correctionLevel = "M"
    guard let output = filter.outputImage?.transformed(by: CGAffineTransform(scaleX: 8, y: 8)) else { return nil }
    let rep = NSCIImageRep(ciImage: output)
    let image = NSImage(size: rep.size)
    image.addRepresentation(rep)
    return image
}

struct StatusView: View {
    @ObservedObject var model: BotModel

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Circle().fill(color).frame(width: 12, height: 12)
                Text(title).font(.title2).bold()
                if !model.edition.isEmpty { Text(model.edition).foregroundColor(.secondary) }
            }
            Text(detail).foregroundColor(.secondary)
            HStack {
                // not focusable: a stray Space or Return must not stop the bot
                Button("Start") { model.service("daemon") }.disabled(model.busy || isRunning).focusable(false)
                Button("Stop") { model.service("stop") }.disabled(model.busy || !isRunning).focusable(false)
                Button("Restart") { model.service("restart") }.disabled(model.busy || !isRunning).focusable(false)
                if model.busy { ProgressView().scaleEffect(0.6) }
            }
            if !model.note.isEmpty { Text(model.note).font(.callout).foregroundColor(.orange) }
            Spacer()
            Text("Work with your agents in Telegram. This app only runs the bot on this Mac.")
                .font(.footnote).foregroundColor(.secondary)
        }
        .padding(20)
    }

    var isRunning: Bool { if case .running = model.state { return true } else { return false } }
    var color: Color { isRunning ? .green : (model.state == .notInstalled ? .red : .gray) }
    var title: String {
        switch model.state {
        case .running: return "Running"
        case .stopped: return "Stopped"
        case .notInstalled: return "Not installed"
        }
    }
    var detail: String {
        switch model.state {
        case .running(let pid): return "In the background (PID \(pid)). Closing this window keeps it running."
        case .stopped: return model.hasToken ? "Press Start to run the bot in the background." : "Set up the bot first (Setup tab)."
        case .notInstalled: return "No kickagents found in \(model.install.dir.path). Run the installer."
        }
    }
}

struct SetupView: View {
    @ObservedObject var model: BotModel
    @State private var token = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                Text("1. Your own Telegram bot").font(.headline)
                Text("In Telegram open @BotFather, send /newbot, choose a name and a username ending in \"bot\". Paste the token it gives you here. It stays on this Mac.")
                    .fixedSize(horizontal: false, vertical: true)
                HStack {
                    Button("Open @BotFather") { NSWorkspace.shared.open(URL(string: "https://t.me/BotFather")!) }
                    if model.hasToken { Label("Token saved", systemImage: "checkmark.circle.fill").foregroundColor(.green) }
                }
                HStack {
                    SecureField("123456789:AA…", text: $token).textFieldStyle(.roundedBorder)
                    Button(model.hasToken ? "Replace" : "Connect") { model.connect(token: token); token = "" }
                        .disabled(token.isEmpty || model.busy)
                }
                if model.busy { ProgressView().scaleEffect(0.6) }
                if !model.note.isEmpty { Text(model.note).font(.callout) }
                Divider()
                Text("2. Pair your phone").font(.headline)
                if model.paired {
                    Label("Paired. Pick the agent and folders in Telegram.", systemImage: "checkmark.circle.fill")
                        .foregroundColor(.green)
                } else if !model.pairingLink.isEmpty {
                    Text("Scan with your phone camera and press Start in Telegram. The first account that opens it becomes the bot's only owner.")
                        .fixedSize(horizontal: false, vertical: true)
                    if let img = qrImage(model.pairingLink) {
                        Image(nsImage: img).interpolation(.none).resizable().frame(width: 180, height: 180)
                    }
                    HStack {
                        Button("Copy link") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(model.pairingLink, forType: .string)
                        }
                        Button("Open in Telegram on this Mac") { NSWorkspace.shared.open(URL(string: model.pairingLink)!) }
                    }
                } else {
                    Text(model.hasToken ? "Waiting for the pairing code…" : "Connect the bot first.").foregroundColor(.secondary)
                }
            }
            .padding(20)
        }
        .onAppear { model.loadPairingLink() }
    }
}

struct LogsView: View {
    @ObservedObject var model: BotModel
    let timer = Timer.publish(every: 2, on: .main, in: .common).autoconnect()

    var body: some View {
        VStack(alignment: .leading) {
            ScrollView {
                Text(model.logs.isEmpty ? "No logs yet." : model.logs)
                    .font(.system(.footnote, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(8)
            }
            HStack {
                Text("Tokens are masked.").font(.footnote).foregroundColor(.secondary)
                Spacer()
                Button("Open folder") { NSWorkspace.shared.open(model.install.dir) }
            }.padding([.horizontal, .bottom], 8)
        }
        .onAppear { model.loadLogs() }
        .onReceive(timer) { _ in model.loadLogs() }
    }
}

struct SettingsView: View {
    @ObservedObject var model: BotModel
    @State private var openAtLogin = SMAppService.mainApp.status == .enabled
    @State private var loginNote = ""

    var body: some View {
        Form {
            Toggle("Open this app at login", isOn: $openAtLogin)
                .onChange(of: openAtLogin) { on in
                    do {
                        if on { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
                        loginNote = ""
                    } catch {
                        loginNote = "macOS did not allow it: \(error.localizedDescription)"
                        openAtLogin = SMAppService.mainApp.status == .enabled
                    }
                }
            Text("The bot itself already starts at login in the background, with or without this app.")
                .font(.footnote).foregroundColor(.secondary)
            if !loginNote.isEmpty { Text(loginNote).font(.footnote).foregroundColor(.orange) }
            LabeledContent("Installed in") { Text(model.install.dir.path).textSelection(.enabled) }
            Button("Open settings file") { NSWorkspace.shared.activateFileViewerSelecting([model.install.secrets]) }
        }
        .padding(20)
    }
}

struct MainView: View {
    @ObservedObject var model: BotModel
    @State private var tab = 0

    var body: some View {
        TabView(selection: $tab) {
            StatusView(model: model).tabItem { Text("Status") }.tag(0)
            SetupView(model: model).tabItem { Text("Setup") }.tag(1)
            LogsView(model: model).tabItem { Text("Logs") }.tag(2)
            SettingsView(model: model).tabItem { Text("Settings") }.tag(3)
        }
        .frame(minWidth: 520, minHeight: 440)
        .padding(8)
        .onAppear { if !model.hasToken || !model.paired { tab = 1 } }
    }
}

// MARK: - App: menu bar item + one window

/// The kickagents mark as a template image (same drawing as bin/macos-menu-bar.swift).
func kickagentsIcon(points: CGFloat = 18) -> NSImage {
    let image = NSImage(size: NSSize(width: points, height: points), flipped: true) { _ in
        guard let ctx = NSGraphicsContext.current?.cgContext else { return false }
        ctx.scaleBy(x: points / 100, y: points / 100)
        NSColor.black.setStroke()
        NSColor.black.setFill()
        let k = NSBezierPath()
        k.lineWidth = 14
        k.lineCapStyle = .round
        k.lineJoinStyle = .round
        k.move(to: NSPoint(x: 14, y: 20)); k.line(to: NSPoint(x: 14, y: 88))
        k.move(to: NSPoint(x: 14, y: 66)); k.line(to: NSPoint(x: 36, y: 46))
        k.move(to: NSPoint(x: 24, y: 58)); k.line(to: NSPoint(x: 46, y: 72))
        k.stroke()
        ctx.saveGState()
        ctx.translateBy(x: 73, y: 44)
        ctx.rotate(by: -14 * .pi / 180)
        ctx.scaleBy(x: 1.5, y: 1.5)
        let antenna = NSBezierPath()
        antenna.lineWidth = 4.5
        antenna.lineCapStyle = .round
        antenna.move(to: NSPoint(x: 0, y: -19.5)); antenna.line(to: NSPoint(x: 0, y: -12.5))
        antenna.stroke()
        NSBezierPath(ovalIn: NSRect(x: -3.5, y: -24, width: 7, height: 7)).fill()
        let head = NSBezierPath(roundedRect: NSRect(x: -14, y: -12.5, width: 28, height: 25), xRadius: 8, yRadius: 8)
        head.append(NSBezierPath(ovalIn: NSRect(x: -9.3, y: -4.3, width: 7.6, height: 7.6)))
        head.append(NSBezierPath(ovalIn: NSRect(x: 1.7, y: -4.3, width: 7.6, height: 7.6)))
        head.windingRule = .evenOdd
        head.fill()
        ctx.restoreGState()
        return true
    }
    image.isTemplate = true
    image.accessibilityDescription = "kickagents"
    return image
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate, NSWindowDelegate {
    let model = BotModel()
    private var statusItem: NSStatusItem!
    private var window: NSWindow?

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.image = kickagentsIcon()
        statusItem.button?.toolTip = "kickagents"
        let menu = NSMenu()
        menu.delegate = self
        statusItem.menu = menu
        model.onStateChange = { [weak self] state in
            // a dimmed icon means the bot is not running
            if case .running = state { self?.statusItem.button?.appearsDisabled = false }
            else { self?.statusItem.button?.appearsDisabled = true }
        }
        model.onStateChange?(model.state)
        if !CommandLine.arguments.contains("--background") { showWindow() }
    }

    // Rebuilt every time it opens, so the status is current.
    func menuNeedsUpdate(_ menu: NSMenu) {
        model.refresh()
        menu.removeAllItems()
        let running: Bool
        switch model.state {
        case .running(let pid):
            running = true
            menu.addItem(disabled("kickagents: running\(model.edition.isEmpty ? "" : " · \(model.edition)")"))
            menu.addItem(disabled("PID \(pid)"))
        case .stopped:
            running = false
            menu.addItem(disabled("kickagents: stopped"))
        case .notInstalled:
            running = false
            menu.addItem(disabled("kickagents: not installed"))
        }
        menu.addItem(.separator())
        if running {
            menu.addItem(item("Restart", #selector(restart)))
            menu.addItem(item("Stop", #selector(stop)))
        } else {
            menu.addItem(item("Start", #selector(start)))
        }
        menu.addItem(item("Open kickagents…", #selector(openWindow), key: "o"))
        menu.addItem(.separator())
        menu.addItem(item("Quit (the bot keeps running)", #selector(quitApp)))
        menu.addItem(item("Stop the bot and quit", #selector(stopAndQuit), key: "q"))
    }

    private func disabled(_ title: String) -> NSMenuItem {
        let i = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        i.isEnabled = false
        return i
    }

    private func item(_ title: String, _ action: Selector, key: String = "") -> NSMenuItem {
        let i = NSMenuItem(title: title, action: action, keyEquivalent: key)
        i.target = self
        return i
    }

    @objc func start() { model.service("daemon") }
    @objc func stop() { model.service("stop") }
    @objc func restart() { model.service("restart") }
    @objc func openWindow() { showWindow() }
    @objc func quitApp() { NSApp.terminate(nil) }
    @objc func stopAndQuit() {
        _ = run("/bin/bash", ["start.sh", "stop"], cwd: model.install.dir)
        NSApp.terminate(nil)
    }

    func showWindow() {
        if window == nil {
            let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 560, height: 480),
                             styleMask: [.titled, .closable, .miniaturizable, .resizable],
                             backing: .buffered, defer: false)
            w.title = "kickagents"
            w.isReleasedWhenClosed = false
            w.contentView = NSHostingView(rootView: MainView(model: model))
            w.center()
            w.delegate = self
            window = w
        }
        NSApp.setActivationPolicy(.regular)       // Dock icon while the window is open
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func windowWillClose(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)     // back to a menu bar only app
    }

    // Double-clicking the app while it runs opens the window.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return true
    }
}

@main
enum KickagentsMain {
    static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        app.run()
    }
}
