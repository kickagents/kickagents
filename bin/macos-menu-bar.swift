import AppKit
import Darwin
import Foundation

final class MenuBarApp: NSObject, NSApplicationDelegate {
    private let watchedPID: pid_t
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private var timer: Timer?

    init(watchedPID: pid_t) {
        self.watchedPID = watchedPID
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let button = statusItem.button {
            if #available(macOS 11.0, *),
               let image = NSImage(systemSymbolName: "paperplane.fill",
                                   accessibilityDescription: "Telegram Agent Bot running") {
                image.isTemplate = true
                button.image = image
            } else {
                button.title = "TG"
            }
            button.toolTip = "Telegram Agent Bot is running"
        }

        let menu = NSMenu()
        let title = NSMenuItem(title: "Telegram Agent Bot: Running", action: nil, keyEquivalent: "")
        title.isEnabled = false
        menu.addItem(title)

        let pidItem = NSMenuItem(title: "PID \(watchedPID)", action: nil, keyEquivalent: "")
        pidItem.isEnabled = false
        menu.addItem(pidItem)
        menu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(title: "Hide Icon", action: #selector(quitIndicator), keyEquivalent: "")
        quitItem.target = self
        menu.addItem(quitItem)

        let quitBotItem = NSMenuItem(title: "Quit Agent Bot", action: #selector(quitBot), keyEquivalent: "q")
        quitBotItem.target = self
        menu.addItem(quitBotItem)
        statusItem.menu = menu

        timer = Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { [weak self] _ in
            self?.terminateIfBotStopped()
        }
        terminateIfBotStopped()
    }

    @objc private func quitIndicator() {
        NSApp.terminate(nil)
    }

    @objc private func quitBot() {
        guard watchedPID > 0 else {
            NSApp.terminate(nil)
            return
        }
        kill(watchedPID, SIGTERM)
        NSApp.terminate(nil)
    }

    private func terminateIfBotStopped() {
        guard watchedPID > 0 else { return }
        if kill(watchedPID, 0) != 0 && errno == ESRCH {
            NSApp.terminate(nil)
        }
    }
}

let watchedPID = CommandLine.arguments.dropFirst().first.flatMap { pid_t($0) } ?? 0
let app = NSApplication.shared
let delegate = MenuBarApp(watchedPID: watchedPID)
app.setActivationPolicy(.accessory)
app.delegate = delegate
app.run()
