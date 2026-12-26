// The guard app (item mcp-357, GUARD-APP-PLAN). Python decides every word and every rule: this file draws the lines of
// the engine host, sends back which button was clicked, and gets the owner's attention. Built by `3ds-mcp guardapp
// build`. The argument `probe` shows one yes-button and prints every mouse event; it never starts a host.

import AppKit

/// The probe: one yes-button in the guard's kind of window, one printed line per event.
@MainActor
private final class Probe: NSObject, NSWindowDelegate {
    private let panel = makePanel(width: 460, height: 220)
    private let button = ClickView(id: "yes", label: "Yes (probe)", style: .main, ledger: Ledger())
    private let words = NSTextField(wrappingLabelWithString: "Wait for blue, then click.")
    private var armedAt = now()

    func start() {
        let root = NSView(frame: NSRect(x: 0, y: 0, width: 460, height: 220))
        words.frame = NSRect(x: 20, y: 120, width: 420, height: 80)
        words.font = .systemFont(ofSize: 20, weight: .semibold)
        words.alignment = .center
        button.frame = NSRect(x: 80, y: 30, width: 300, height: 70)
        root.addSubview(words)
        root.addSubview(button)
        panel.contentView = root
        panel.level = .floating
        panel.delegate = self
        panel.center()
        button.onTouch = { [weak self] event, touch in self?.report(event, touch) }
        button.onPress = { [weak self] in self?.judged(.counted) }
        button.onRefused = { [weak self] verdict in self?.judged(verdict) }
        panel.orderFrontRegardless()
        let timer = Timer(timeInterval: 1.0 / 30, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
        RunLoop.main.add(timer, forMode: .common)
        print("probe: window shown, no host is started")
    }

    private func tick() {
        guard button.readyAt == nil else { return }
        button.progress = min(1, now() - armedAt)
        if button.progress >= 1 { button.readyAt = now() }
    }

    private func report(_ event: NSEvent, _ touch: Touch) {
        let kind = event.type == .leftMouseDown ? "down" : event.type == .leftMouseUp ? "up" : "other"
        let age = String(format: "%.3f", now() - touch.time)
        print("event kind=\(kind) source=\(touch.source) number=\(touch.number) front=\(isFront()) "
              + "seen=\(touch.seen) inside=\(touch.inside) key=\(panel.isKeyWindow) appActive=\(NSApp.isActive) "
              + "age_s=\(age) blue=\(button.readyAt != nil)")
    }

    /// No window of another program overlaps ours from above.
    private func isFront() -> Bool {
        let above = CGWindowListCopyWindowInfo([.optionOnScreenAboveWindow], CGWindowID(panel.windowNumber))
        guard let list = above as? [[String: Any]],
              let ownList = CGWindowListCopyWindowInfo([.optionIncludingWindow], CGWindowID(panel.windowNumber))
              as? [[String: Any]], let own = bounds(ownList.first) else { return false }
        return !list.contains { ($0[kCGWindowLayer as String] as? Int) == 0 && bounds($0)?.intersects(own) == true }
    }

    private func bounds(_ info: [String: Any]?) -> CGRect? {
        guard let value = info?[kCGWindowBounds as String] as? [String: Any] else { return nil }
        return CGRect(dictionaryRepresentation: value as CFDictionary)
    }

    private func judged(_ verdict: Verdict) {
        print("verdict \(verdict.rawValue)")
        words.stringValue = verdict == .counted ? "Counted." : verdict.words
        armedAt = now()
        button.readyAt = nil
        button.progress = 0
    }

    func windowWillClose(_: Notification) { NSApp.terminate(nil) }
}

@main
@MainActor
private enum Main {
    private static var probe: Probe?

    static func main() {
        setvbuf(stdout, nil, _IOLBF, 0)
        let arguments = Array(CommandLine.arguments.dropFirst())
        guard arguments == ["probe"] else { exit(2) }
        let application = NSApplication.shared
        application.setActivationPolicy(.accessory)
        let running = Probe()
        probe = running
        running.start()
        DispatchQueue.main.asyncAfter(deadline: .now() + 600) { exit(0) }
        application.run()
    }
}
