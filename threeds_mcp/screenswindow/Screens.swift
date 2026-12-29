// The screens window (mcp-358): the newest stream picture of each console screen. It reads the files the server writes
// while a stream runs (threeds_mcp/link/livefiles.py) and sends nothing. It never takes the keyboard. The stream itself is
// kept on by screenswindow/feed.py; a picture with no news is dimmed and the line says it is reconnecting.
// Arguments: <state folder> [--snapshot <png>]  (the snapshot draws the window's own content to a file and ends)
import AppKit

let screenNames = ["top", "bottom"]
let freshSeconds = 3.0  // a stream touches its files at least every 500 ms

/// The live folders that exist, by console id: the state folder's own is n1, every other console has its own.
func liveFolders(_ state: URL) -> [(id: String, folder: URL)] {
    let fm = FileManager.default
    var found: [(String, URL)] = []
    if fm.fileExists(atPath: state.appendingPathComponent("live").path) {
        found.append(("n1", state.appendingPathComponent("live")))
    }
    let consoles = state.appendingPathComponent("consoles")
    for id in ((try? fm.contentsOfDirectory(atPath: consoles.path)) ?? []).sorted() {
        let folder = consoles.appendingPathComponent(id).appendingPathComponent("live")
        if fm.fileExists(atPath: folder.path) { found.append((id, folder)) }
    }
    return found.map { (id: $0.0, folder: $0.1) }
}

/// The stream sends pictures lying on their side (narrower than tall); those are turned a quarter left.
func upright(_ data: Data) -> NSImage? {
    guard let image = NSImage(data: data), let rep = image.representations.first else { return nil }
    let w = CGFloat(rep.pixelsWide), h = CGFloat(rep.pixelsHigh)
    image.size = NSSize(width: w, height: h)
    if w >= h { return image }
    return NSImage(size: NSSize(width: h, height: w), flipped: false) { _ in
        let turn = NSAffineTransform()
        turn.translateX(by: h, yBy: 0)
        turn.rotate(byDegrees: 90)
        turn.concat()
        image.draw(in: NSRect(x: 0, y: 0, width: w, height: h))
        return true
    }
}

/// One console: its name, the state line and the two pictures. A picture stays, dimmed, when its file goes quiet.
@MainActor final class Column {
    let id: String
    let label = NSTextField(labelWithString: "")
    let views = [NSImageView(), NSImageView()]
    var data: [Data?] = [nil, nil]
    var seen = false

    init(id: String, into parent: NSView) {
        self.id = id
        label.textColor = .lightGray
        label.alignment = .center
        label.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        parent.addSubview(label)
        for view in views {
            view.imageScaling = .scaleProportionallyUpOrDown
            parent.addSubview(view)
        }
    }

    func refresh(_ folder: URL?) {
        var live = false
        for (index, name) in screenNames.enumerated() {
            var fresh = false
            if let file = folder?.appendingPathComponent(name + ".jpg"),
               let when = (try? FileManager.default.attributesOfItem(atPath: file.path))?[.modificationDate] as? Date {
                seen = true
                fresh = Date().timeIntervalSince(when) < freshSeconds
                if let bytes = try? Data(contentsOf: file), bytes != data[index], let image = upright(bytes) {
                    data[index] = bytes
                    views[index].image = image
                }
            }
            live = live || fresh
            views[index].alphaValue = fresh ? 1 : 0.35
        }
        label.stringValue = id + ": " + (live ? "live" : seen ? "reconnecting\u{2026}" : "connecting\u{2026}")
    }
}

/// Lays the consoles side by side: the top screen 400x240, the bottom one 320x240, to the same scale.
final class Board: NSView {
    var columns: [Column] = []
    override var isFlipped: Bool { true }
    override func draw(_ dirty: NSRect) {
        NSColor.black.setFill()
        dirty.fill()
    }
    override func layout() {
        super.layout()
        let count = CGFloat(max(columns.count, 1)), wide = bounds.width / count, line: CGFloat = 18
        let top = max(0, min(wide, (bounds.height - line) / 1.2))
        for (index, column) in columns.enumerated() {
            let left = CGFloat(index) * wide, mid = left + wide / 2
            column.label.frame = NSRect(x: left, y: 2, width: wide, height: line - 2)
            column.views[0].frame = NSRect(x: mid - top / 2, y: line, width: top, height: top * 0.6)
            column.views[1].frame = NSRect(x: mid - top * 0.4, y: line + top * 0.6, width: top * 0.8, height: top * 0.6)
        }
    }
}

/// A panel that can be moved, sized and closed but never becomes the window that gets the keys.
final class QuietPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

@MainActor final class Screens: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let state: URL, snapshot: String?
    let board = Board(frame: NSRect(x: 0, y: 0, width: 420, height: 522))
    let waiting = NSTextField(labelWithString: "waiting for a picture")
    var window: QuietPanel!

    init(state: URL, snapshot: String?) {
        self.state = state
        self.snapshot = snapshot
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        window = QuietPanel(contentRect: board.frame, styleMask: [.titled, .closable, .resizable, .nonactivatingPanel],
                            backing: .buffered, defer: false)
        window.title = "3DS screens"
        window.isReleasedWhenClosed = false
        window.hidesOnDeactivate = false
        window.becomesKeyOnlyIfNeeded = true
        window.delegate = self
        window.contentView = board
        waiting.textColor = .gray
        waiting.sizeToFit()
        waiting.setFrameOrigin(NSPoint(x: 140, y: 250))
        board.addSubview(waiting)
        tick()
        if let path = snapshot {
            write(path)
            exit(0)
        }
        if let screen = NSScreen.main {
            let area = screen.visibleFrame
            window.setFrameTopLeftPoint(NSPoint(x: area.maxX - window.frame.width - 20, y: area.maxY - 20))
        }
        window.orderFrontRegardless()  // in view, without taking the keyboard
        Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { _ in MainActor.assumeIsolated { self.tick() } }
    }

    func windowWillClose(_ note: Notification) { NSApp.terminate(nil) }

    func tick() {
        let folders = liveFolders(state)
        var added = false
        for (id, _) in folders where !board.columns.contains(where: { $0.id == id }) {
            board.columns.append(Column(id: id, into: board))
            added = true
        }
        if added {
            waiting.isHidden = true
            resize()
        }
        for column in board.columns {
            column.refresh(folders.first(where: { $0.id == column.id })?.folder)
        }
    }

    /// Room for every console, the window's top left corner kept where it is.
    func resize() {
        var frame = window.frame
        let corner = NSPoint(x: frame.minX, y: frame.maxY)
        let wanted = CGFloat(420 * board.columns.count)
        frame.size.width = min(wanted, NSScreen.main?.visibleFrame.width ?? wanted)
        window.setFrame(frame, display: false)
        window.setFrameTopLeftPoint(corner)
        if let area = NSScreen.main?.visibleFrame, window.frame.maxX > area.maxX {
            window.setFrameTopLeftPoint(NSPoint(x: max(area.minX, area.maxX - window.frame.width), y: corner.y))
        }
        board.needsLayout = true
    }

    func write(_ path: String) {
        board.needsLayout = true
        board.layoutSubtreeIfNeeded()
        guard let rep = board.bitmapImageRepForCachingDisplay(in: board.bounds) else { exit(1) }
        board.cacheDisplay(in: board.bounds, to: rep)
        // the bitmap has the colours of the Mac's display; the file is sRGB on every Mac
        guard let plain = rep.converting(to: .sRGB, renderingIntent: .default),
              let png = plain.representation(using: .png, properties: [:]),
              (try? png.write(to: URL(fileURLWithPath: path))) != nil else { exit(1) }
        for column in board.columns { print(column.label.stringValue) }
        fflush(stdout)
    }
}

MainActor.assumeIsolated {
    let args = CommandLine.arguments
    guard args.count == 2 || (args.count == 4 && args[2] == "--snapshot") else { exit(2) }
    let app = NSApplication.shared
    let screens = Screens(state: URL(fileURLWithPath: args[1], isDirectory: true), snapshot: args.count == 4 ? args[3] : nil)
    app.delegate = screens
    app.setActivationPolicy(.accessory)
    withExtendedLifetime(screens) { app.run() }
}
