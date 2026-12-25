// The menu bar icon of the unattended switch (UNATTENDED-SWITCH-PLAN 1.1 to 1.3). Python decides every word: this file
// draws the lines of `3ds-mcp unattended watch` (the shape is in unattended/menuline.py) and runs what a click names.
// Built by `3ds-mcp menubar`. The flag MENU_TEST makes the tests' build, which is never installed.

import AppKit

private let notKnown = "Not known: the 3ds-mcp program does not answer. Run 3ds-mcp menubar."
private let silenceLimit: UInt64 = 20_000_000_000  // ns without a line
private let killAfter: Double = 5  // s after a silent reader was asked to end
#if MENU_TEST
private let silenceEnd = UInt64(ProcessInfo.processInfo.environment["MENU_SILENCE_END_S"] ?? "").map {
    $0 * 1_000_000_000
} ?? 60_000_000_000
#else
private let silenceEnd: UInt64 = 60_000_000_000  // ns without a line until the reader is ended
#endif
private let opposite = ["on": "off", "off": "on"]
private let failedText = "The last click did not work."
private let restartDelays: [Double] = [1, 5, 30]  // the last one repeats
private let steadyAfter: UInt64 = 30_000_000_000  // a reader that lived this long starts the delays again
private let maxLineBytes = 65_536
private let childVariables = ["HOME", "USER", "LOGNAME", "PATH", "LANG"]  // and no others
private let symbols = [
    "on": "gamecontroller.fill", "off": "gamecontroller", "needs": "exclamationmark.triangle.fill",
    "busy": "ellipsis", "unknown": "questionmark.circle",
]
private let kinds: Set<String> = ["text", "note", "click", "sep", "quit"]

/// Nanoseconds on a clock that stops while the Mac sleeps.
private func uptime() -> UInt64 { clock_gettime_nsec_np(CLOCK_UPTIME_RAW) }

private struct Row: Decodable {
    let kind: String
    let text: String
    let tick: Bool?
    let run: [String]?
}

private struct Line: Decodable {
    let v: Int
    let shape: String
    let says: String
    let rows: [Row]

    /// The menu that `data` asks for; nil for anything that is not understood.
    static func read(_ data: Data) -> Line? {
        guard let line = try? JSONDecoder().decode(Line.self, from: data), line.v == 1, symbols[line.shape] != nil,
              line.rows.allSatisfy({ kinds.contains($0.kind) && ($0.run == nil || $0.kind == "click") })
        else { return nil }
        return line
    }

    static let unknown = Line(v: 1, shape: "unknown", says: notKnown, rows: [
        Row(kind: "text", text: notKnown, tick: nil, run: nil),
        Row(kind: "sep", text: "", tick: nil, run: nil),
        Row(kind: "quit", text: "Quit", tick: nil, run: nil),
    ])
}

/// The sign of life of the reader.
private struct Alive: Decodable {
    let v: Int
    let alive: Bool
}

private struct Config: Decodable {
    let v: Int
    let python: String
    let root: String

    static func read(_ file: URL) -> Config? {
        guard let data = try? Data(contentsOf: file),
              let config = try? JSONDecoder().decode(Config.self, from: data), config.v == 1
        else { return nil }
        return config
    }

    /// `<python> -m threeds_mcp <arguments>` in the program's folder, with the few variables a child may have.
    func process(_ arguments: [String]) -> Process {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-m", "threeds_mcp"] + arguments
        process.currentDirectoryURL = URL(fileURLWithPath: root, isDirectory: true)
        process.environment = ProcessInfo.processInfo.environment.filter { childVariables.contains($0.key) }
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        return process
    }
}

/// The real menu of `line`; `target` gets `clicked(_:)` and `quit(_:)`.
@MainActor
private func fill(_ menu: NSMenu, with line: Line, target: AnyObject?) {
    menu.autoenablesItems = false
    menu.removeAllItems()
    for row in line.rows {
        if row.kind == "sep" {
            menu.addItem(.separator())
            continue
        }
        let item = NSMenuItem(title: row.text, action: nil, keyEquivalent: "")
        item.representedObject = row
        item.state = row.tick == true ? .on : .off
        switch row.kind {
        case "click":
            let runs = !(row.run ?? []).isEmpty
            item.isEnabled = runs
            item.action = runs ? #selector(Menu.clicked(_:)) : nil
        case "quit":
            item.action = #selector(Menu.quit(_:))
        case "note":
            item.isEnabled = false
        default:
            break
        }
        item.target = target
        menu.addItem(item)
    }
}

@MainActor
private func image(for line: Line) -> NSImage? {
    let image = symbols[line.shape].flatMap { NSImage(systemSymbolName: $0, accessibilityDescription: line.says) }
    image?.isTemplate = true
    return image
}

/// What was drawn, read back from the real menu, as one line of JSON.
@MainActor
private func describe(_ menu: NSMenu, _ line: Line) -> String {
    let rows: [[String: Any]] = menu.items.map { item in
        let row = item.representedObject as? Row
        let tick: Any = row?.tick == nil ? NSNull() : item.state == .on
        return ["kind": item.isSeparatorItem ? "sep" : row?.kind ?? "", "text": item.title, "tick": tick,
                "enabled": item.isEnabled]
    }
    let drawn = image(for: line)
    let all: [String: Any] = ["shape": line.shape, "says": drawn?.accessibilityDescription ?? "",
                              "image": drawn != nil, "rows": rows]
    guard let data = try? JSONSerialization.data(withJSONObject: all, options: [.sortedKeys]) else { return "{}" }
    return String(decoding: data, as: UTF8.self)
}

/// The running icon: the reader child, the menu and the clicks. Without a status item it draws nothing on the screen.
@MainActor
private final class Menu: NSObject {
    private let configFile: URL
    private let menu = NSMenu()
    private var statusItem: NSStatusItem?
    private var reader: Process?
    private var generation = 0  // of the reader; what an older one says is dropped
    private var startedAt: UInt64 = 0
    private var failures = 0
    private var pending = Data()
    private var latest: Line?  // the last menu of this reader
    private var heardAt: UInt64 = 0
    private var stale = true  // the question mark is shown
    private var running: [String: Int] = [:]  // the number of the command that runs, by its word
    private var clicks = 0
    private var failed = false  // the last click's command did not end with 0
    private var ending = 0  // the reader that was asked to end
    private var ticker: Timer?
    /// Called after every menu that was drawn, and after a click's command has ended (the tests' build).
    var drawn: ((Menu) -> Void)?
    var clickEnded: (() -> Void)?

    init(configFile: URL) {
        self.configFile = configFile
    }

    func start(visible: Bool) {
        if visible {
            let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
            item.autosaveName = "3ds-mcp-menu"  // macOS keeps its place
            item.menu = menu
            statusItem = item
        }
        draw(Line.unknown)
        let ticker = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.checkSilence() }
        }
        RunLoop.main.add(ticker, forMode: .common)  // also while the menu is open
        self.ticker = ticker
        startReader()
    }

    private func draw(_ line: Line) {
        var shown = line
        if failed {
            shown = Line(v: line.v, shape: line.shape, says: line.says,
                         rows: [Row(kind: "text", text: failedText, tick: nil, run: nil)] + line.rows)
        }
        fill(menu, with: shown, target: self)
        if let button = statusItem?.button {
            button.image = image(for: line)
            button.title = button.image == nil ? "3ds?" : ""
            button.toolTip = line.says
            button.setAccessibilityLabel(line.says)
        }
        drawn?(self)
    }

    private func redraw() {
        draw(stale ? Line.unknown : latest ?? Line.unknown)
    }

    private func showUnknown() {
        if stale { return }
        stale = true
        draw(Line.unknown)
    }

    /// A silent reader is not believed, and after `silenceEnd` it is ended, so that `readerEnded` starts another.
    private func checkSilence() {
        let silent = uptime() - heardAt
        if silent >= silenceLimit { showUnknown() }
        guard silent >= silenceEnd, ending != generation, let process = reader else { return }
        ending = generation
        let which = generation
        process.terminate()
        DispatchQueue.main.asyncAfter(deadline: .now() + killAfter) { [weak self] in
            MainActor.assumeIsolated { self?.killReader(which) }
        }
    }

    private func killReader(_ which: Int) {
        guard which == generation, let process = reader, process.isRunning else { return }
        kill(process.processIdentifier, SIGKILL)
    }

    // MARK: the reader

    private func startReader() {
        generation += 1
        let mine = generation
        pending = Data()
        latest = nil
        startedAt = uptime()
        heardAt = startedAt
        guard let process = Config.read(configFile)?.process(["unattended", "watch"]) else {
            readerEnded(mine)
            return
        }
        let pipe = Pipe()
        process.standardOutput = pipe
        pipe.fileHandleForReading.readabilityHandler = { @Sendable [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.received(data, from: mine) } }
        }
        process.terminationHandler = { @Sendable [weak self] _ in
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.readerEnded(mine) } }
        }
        do {
            try process.run()
            reader = process
        } catch {
            pipe.fileHandleForReading.readabilityHandler = nil
            readerEnded(mine)
        }
    }

    private func readerEnded(_ which: Int) {
        guard which == generation else { return }
        generation += 1
        reader = nil
        latest = nil
        showUnknown()
        if uptime() - startedAt >= steadyAfter { failures = 0 }
        let delay = restartDelays[min(failures, restartDelays.count - 1)]
        failures += 1
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            MainActor.assumeIsolated { self?.startReader() }
        }
    }

    private func received(_ data: Data, from which: Int) {
        guard which == generation else { return }
        pending.append(data)
        while let end = pending.firstIndex(of: 0x0A) {
            let text = Data(pending[pending.startIndex..<end])
            pending = Data(pending[pending.index(after: end)...])
            take(text)
        }
        if pending.count > maxLineBytes {
            pending = Data()
            latest = nil
            showUnknown()
        }
    }

    private func take(_ text: Data) {
        if let sign = try? JSONDecoder().decode(Alive.self, from: text), sign.v == 1, sign.alive {
            heardAt = uptime()
            if stale, let latest {  // it was only silent: what it said last still holds
                stale = false
                draw(latest)
            }
        } else if let line = Line.read(text) {
            heardAt = uptime()
            latest = line
            stale = false
            failed = false  // a new menu: it tells what holds now
            draw(line)
        } else {
            latest = nil
            showUnknown()
        }
    }

    // MARK: clicks

    /// One command of a kind at a time, so `off` and the setting never wait for `on`. The output is thrown away, the
    /// reader tells the result; a command that does not end with 0 is also said here, in case the reader cannot.
    @objc func clicked(_ item: NSMenuItem) {
        guard let row = item.representedObject as? Row, let run = row.run, run.count > 1, running[run[1]] == nil,
              let process = Config.read(configFile)?.process(run)
        else { return }
        let word = run[1]
        clicks += 1
        let number = clicks
        process.terminationHandler = { @Sendable [weak self] ended in
            let worked = ended.terminationStatus == 0
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.commandEnded(word, number, worked) } }
        }
        running[word] = number
        if let other = opposite[word] { running[other] = nil }  // what was asked before no longer counts
        if failed {
            failed = false
            redraw()
        }
        do {
            try process.run()
        } catch {
            commandEnded(word, number, false)
        }
    }

    private func commandEnded(_ word: String, _ number: Int, _ worked: Bool) {
        if running[word] == number {
            running[word] = nil
            if !worked {
                failed = true
                redraw()
            }
        }
        clickEnded?()
    }

    /// Ends the reader and this program, nothing else.
    @objc func quit(_: Any?) {
        stop(0)
    }

    func stop(_ code: Int32) -> Never {
        reader?.terminate()
        exit(code)
    }

#if MENU_TEST
    var described: String { describe(menu, stale ? Line.unknown : latest ?? Line.unknown) }
    var hasReaderLine: Bool { !stale }
    var isClicking: Bool { !running.isEmpty }

    /// Where the icon is, as `screencapture -R` counts: left, top, width, height; empty without an icon.
    var place: String {
        guard let frame = statusItem?.button?.window?.frame, let screen = NSScreen.screens.first else { return "" }
        return [frame.minX, screen.frame.height - frame.maxY, frame.width, frame.height]
            .map { String(Int($0)) }.joined(separator: ",")
    }

    /// As a person's click: only a row that is not greyed out does anything.
    func click(_ row: Int) -> Bool {
        guard menu.items.indices.contains(row), menu.items[row].isEnabled, menu.items[row].action != nil
        else { return false }
        menu.performActionForItem(at: row)
        return true
    }
#endif
}

/// True when no other copy holds the lock beside `configFile`; the lock is held until this program ends.
private func onlyCopy(_ configFile: URL) -> Bool {
    let path = configFile.deletingLastPathComponent().appendingPathComponent("menubar.lock").path
    let descriptor = open(path, O_RDWR | O_CREAT | O_CLOEXEC, 0o600)
    return descriptor < 0 || flock(descriptor, LOCK_EX | LOCK_NB) == 0  // no lock file: show the icon
}

private func installedConfig() -> URL {
    let home = ProcessInfo.processInfo.environment["HOME"] ?? NSHomeDirectory()
    return URL(fileURLWithPath: home).appendingPathComponent(".local/state/3ds-mcp/menubar.json")
}

@main
@MainActor
private enum Main {
    static func main() {
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments.isEmpty {
            run(installedConfig(), visible: true, only: true) { _ in }
        } else if arguments.count == 2, arguments[0] == "--dump" {
            dump(URL(fileURLWithPath: arguments[1]))
        }
#if MENU_TEST
        test(arguments)
#endif
        exit(2)
    }

    /// Builds the real menu from the line in `file`, prints it and ends; no icon.
    private static func dump(_ file: URL) -> Never {
        guard let data = try? Data(contentsOf: file) else { exit(2) }
        let line = Line.read(data) ?? Line.unknown
        let menu = NSMenu()
        fill(menu, with: line, target: nil)
        print(describe(menu, line))
        exit(0)
    }

    private static func run(_ configFile: URL, visible: Bool, only: Bool, then: (Menu) -> Void) {
        if only && !onlyCopy(configFile) { exit(0) }  // one more copy ends at once
        let application = NSApplication.shared
        application.setActivationPolicy(.accessory)  // no Dock icon, never the focus
        let menu = Menu(configFile: configFile)
        then(menu)
        menu.start(visible: visible)
        application.run()
    }

#if MENU_TEST
    /// `--click <row[,row]>`, `--watch <seconds>` (both without an icon) and `--show <seconds>` (the icon, 5 s at most),
    /// each followed by `--config <file>`. Returns for anything else.
    private static func test(_ arguments: [String]) {
        guard arguments.count == 4, arguments[2] == "--config" else { return }
        setvbuf(stdout, nil, _IOLBF, 0)
        let configFile = URL(fileURLWithPath: arguments[3])
        switch arguments[0] {
        case "--click":
            let rows = arguments[1].split(separator: ",").compactMap { Int($0) }
            guard !rows.isEmpty else { return }
            run(configFile, visible: false, only: false) { menu in
                var done = false
                menu.clickEnded = { if !menu.isClicking { menu.stop(0) } }
                menu.drawn = { menu in
                    print(menu.described)
                    guard menu.hasReaderLine, !done else { return }
                    done = true
                    let ran = rows.map { menu.click($0) }
                    print("clicked \(ran)")
                    if !menu.isClicking { DispatchQueue.main.asyncAfter(deadline: .now() + 1) { menu.stop(1) } }
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + 15) { menu.stop(3) }
            }
        case "--watch", "--show":
            let visible = arguments[0] == "--show"
            guard let seconds = Double(arguments[1]), seconds > 0, !visible || seconds <= 5 else { return }
            run(configFile, visible: visible, only: true) { menu in
                let began = uptime()
                menu.drawn = { menu in
                    print("\(Double(uptime() - began) / 1e9) \(menu.described)")
                    if visible {  // the icon has its place only a moment after it is made
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { print("place \(menu.place)") }
                    }
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + seconds) { menu.stop(0) }
            }
        default:
            return
        }
    }
#endif
}
