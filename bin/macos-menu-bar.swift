import AppKit
import Darwin
import Foundation

/// The kickagents mark (the "K" and the robot from assets/brand) drawn as a template image:
/// one color with transparent eyes, so macOS tints it for light and dark menu bars.
/// Same shapes as the 100x100 brand favicon (y down), with the robot enlarged so it reads at 18 pt.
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
        let head = NSBezierPath(roundedRect: NSRect(x: -14, y: -12.5, width: 28, height: 25),
                                xRadius: 8, yRadius: 8)
        // eyes are holes, slightly larger than in the SVG so they survive the small size
        head.append(NSBezierPath(ovalIn: NSRect(x: -9.3, y: -4.3, width: 7.6, height: 7.6)))
        head.append(NSBezierPath(ovalIn: NSRect(x: 1.7, y: -4.3, width: 7.6, height: 7.6)))
        head.windingRule = .evenOdd
        head.fill()
        ctx.restoreGState()
        return true
    }
    image.isTemplate = true
    image.accessibilityDescription = "kickagents running"
    return image
}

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
            button.image = kickagentsIcon()
            button.toolTip = "kickagents is running"
        }

        let menu = NSMenu()
        let title = NSMenuItem(title: "kickagents: running", action: nil, keyEquivalent: "")
        title.isEnabled = false
        menu.addItem(title)

        let pidItem = NSMenuItem(title: "PID \(watchedPID)", action: nil, keyEquivalent: "")
        pidItem.isEnabled = false
        menu.addItem(pidItem)
        menu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(title: "Hide Icon", action: #selector(quitIndicator), keyEquivalent: "")
        quitItem.target = self
        menu.addItem(quitItem)

        let quitBotItem = NSMenuItem(title: "Quit kickagents", action: #selector(quitBot), keyEquivalent: "q")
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

// `--render-icon FILE.png`: write the icon at 2x and exit (used to check the drawing).
let cliArgs = Array(CommandLine.arguments.dropFirst())
if cliArgs.first == "--render-icon", cliArgs.count > 1 {
    let icon = kickagentsIcon()
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 36, pixelsHigh: 36,
                               bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                               colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    rep.size = icon.size
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    icon.draw(in: NSRect(origin: .zero, size: icon.size))
    NSGraphicsContext.restoreGraphicsState()
    let ok = (try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: cliArgs[1]))) != nil
    exit(ok ? 0 : 1)
}

let watchedPID = cliArgs.first.flatMap { pid_t($0) } ?? 0
let app = NSApplication.shared
let delegate = MenuBarApp(watchedPID: watchedPID)
app.setActivationPolicy(.accessory)
app.delegate = delegate
app.run()
