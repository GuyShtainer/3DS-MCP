// The guard app's own buttons (GUARD-APP-PLAN 2 "How a click behaves" and 3 "A person's click or a scripted one").
// A yes-button is not a system control: it judges the mouse-down and the mouse-up that are handed to it, never "the
// current event", and it offers accessibility no press. No-buttons and Stop work with any click.

import AppKit

/// Seconds since the Mac started, the clock of `NSEvent.timestamp`.
func now() -> TimeInterval { ProcessInfo.processInfo.systemUptime }

/// The mouse-down or mouse-up of one click, as plain values.
struct Touch {
    let inside: Bool
    let source: Int64  // the process that posted the event; 0 for the hardware
    let number: Int
    let time: TimeInterval
    let seen: Bool  // the window is visible and its display is awake
}

enum Verdict: String {
    case counted, tooEarly, notByHand, notSeen, usedTwice, draggedOff

    /// What the owner reads when the click did not count.
    var words: String {
        switch self {
        case .counted: ""
        case .tooEarly: "Not counted. Click again when the button is blue."
        case .notByHand, .usedTwice: "Not counted. Only a click by hand counts."
        case .notSeen: "Not counted. Click again when the whole window shows."
        case .draggedOff: "Not counted. Let go of the click on the button."
        }
    }
}

/// The event numbers that were used, shared by every yes-button.
@MainActor
final class Ledger {
    private var used: Set<Int> = []

    /// False when `number` was used before.
    func use(_ number: Int) -> Bool { used.insert(number).inserted }
}

/// Judges one click on a yes-button. The press must begin after the button turned blue.
@MainActor
struct Judge {
    let ledger: Ledger
    private var refused: Verdict?
    private var pressed = false

    init(ledger: Ledger) { self.ledger = ledger }

    /// `readyAt`: when the button turned blue; nil while it is grey.
    mutating func press(_ touch: Touch, readyAt: TimeInterval?) {
        pressed = true
        if touch.source != 0 {
            refused = .notByHand
        } else if readyAt.map({ touch.time < $0 }) ?? true {
            refused = .tooEarly
        } else if !touch.seen {
            refused = .notSeen
        } else if !ledger.use(touch.number) {
            refused = .usedTwice
        } else {
            refused = nil
        }
    }

    /// The verdict of the click; nil for a release that no press on this button came before.
    mutating func release(_ touch: Touch) -> Verdict? {
        guard pressed else { return nil }
        pressed = false
        if let refused { return refused }
        if touch.source != 0 { return .notByHand }
        if !touch.seen { return .notSeen }
        return touch.inside ? .counted : .draggedOff
    }
}

final class ClickView: NSView {
    enum Style { case main, yes, plain, stop }

    let id: String
    let style: Style
    var label: String { didSet { needsDisplay = true } }
    var isYes: Bool { style == .main || style == .yes }
    /// When the button turned blue; nil while it is grey. Only a yes-button waits.
    var readyAt: TimeInterval? { didSet { needsDisplay = true } }
    var progress: Double = 0 { didSet { needsDisplay = true } }  // of the grey button's bar, 0 to 1
    var muted = false { didSet { needsDisplay = true } }  // a click is on its way: nothing more is taken
    var quiet = false { didSet { needsDisplay = true } }  // the look only: a ready yes-button is drawn as a plain one
    var onPress: (() -> Void)?
    var onRefused: ((Verdict) -> Void)?
    var onTouch: ((NSEvent, Touch) -> Void)?  // the probe prints every event
    private var judge: Judge
    private var held = false { didSet { needsDisplay = true } }

    init(id: String, label: String, style: Style, ledger: Ledger) {
        self.id = id
        self.label = label
        self.style = style
        judge = Judge(ledger: ledger)
        super.init(frame: .zero)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override var isFlipped: Bool { true }
    override var mouseDownCanMoveWindow: Bool { false }
    override var acceptsFirstResponder: Bool { false }  // no yes by keyboard
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }  // the first click counts in a window behind

    private var seen: Bool {
        guard let window, window.isVisible, window.occlusionState.contains(.visible) else { return false }
        let key = NSDeviceDescriptionKey("NSScreenNumber")
        let display = (window.screen?.deviceDescription[key] as? NSNumber)?.uint32Value ?? CGMainDisplayID()
        return CGDisplayIsAsleep(display) == 0
    }

#if GUARD_TEST
    var seenForTest: Bool?  // the tests have no window
#endif

    private func touch(_ event: NSEvent) -> Touch {
        var visible = seen
#if GUARD_TEST
        visible = seenForTest ?? visible
#endif
        return Touch(inside: bounds.contains(convert(event.locationInWindow, from: nil)),
                     source: event.cgEvent?.getIntegerValueField(.eventSourceUnixProcessID) ?? -1,
                     number: event.eventNumber, time: event.timestamp, seen: visible)
    }

    override func mouseDown(with event: NSEvent) {
        let touch = touch(event)
        onTouch?(event, touch)
        guard !muted else { return }
        held = true
        if isYes { judge.press(touch, readyAt: readyAt) }
    }

    override func mouseUp(with event: NSEvent) {
        let touch = touch(event)
        onTouch?(event, touch)
        let wasHeld = held
        held = false
        guard !muted else { return }
        if !isYes {
            if wasHeld && touch.inside { onPress?() }
        } else if let verdict = judge.release(touch) {
            if verdict == .counted { onPress?() } else { onRefused?(verdict) }
        }
    }

    // MARK: accessibility

    override func isAccessibilityElement() -> Bool { true }
    override func accessibilityRole() -> NSAccessibility.Role? { isYes ? .staticText : .button }
    override func accessibilityLabel() -> String? { label }
    override func accessibilityValue() -> Any? { label }

    override func isAccessibilitySelectorAllowed(_ selector: Selector) -> Bool {
        if isYes && selector == #selector(NSAccessibilityProtocol.accessibilityPerformPress) { return false }
        return super.isAccessibilitySelectorAllowed(selector)
    }

    override func accessibilityPerformPress() -> Bool {
        guard !muted else { return false }
        if isYes {
            onRefused?(.notByHand)
            return false
        }
        onPress?()
        return true
    }

    // MARK: drawing

    override func draw(_: NSRect) {
        let box = bounds.insetBy(dx: 1, dy: 1)
        let shape = NSBezierPath(roundedRect: box, xRadius: 10, yRadius: 10)
        let blue = isYes && readyAt != nil && !muted
        let fill: NSColor
        var ink = NSColor.labelColor
        let look = quiet && style == .yes && blue ? .plain : style
        switch look {
        case .main, .yes:  // one solid button; a second yes is only tinted blue
            fill = !blue ? .systemGray.withAlphaComponent(0.22)
                : style == .main ? .systemBlue : .systemBlue.withAlphaComponent(0.2)
            ink = !blue ? .secondaryLabelColor : style == .main ? .white : .systemBlue
        case .plain:
            fill = .controlColor
        case .stop:
            fill = .systemRed.withAlphaComponent(0.14)
            ink = .systemRed
        }
        (held && (blue || !isYes) ? fill.blended(withFraction: 0.25, of: .black) ?? fill : fill).setFill()
        shape.fill()
        if isYes && !blue && !muted {
            NSGraphicsContext.saveGraphicsState()
            shape.addClip()
            NSColor.systemGray.withAlphaComponent(0.4).setFill()
            NSRect(x: box.minX, y: box.minY, width: box.width * progress, height: box.height).fill()
            NSGraphicsContext.restoreGraphicsState()
        }
        if look != .main && look != .yes {
            (look == .stop ? NSColor.systemRed.withAlphaComponent(0.5) : .separatorColor).setStroke()
            shape.stroke()
        }
        let size: CGFloat = look == .main || look == .stop ? 20 : 16
        let paragraph = NSMutableParagraphStyle()
        paragraph.alignment = .center
        let text = NSAttributedString(string: label, attributes: [
            .font: NSFont.systemFont(ofSize: size, weight: look == .plain ? .medium : .bold),
            .foregroundColor: muted && !isYes ? NSColor.tertiaryLabelColor : ink, .paragraphStyle: paragraph,
        ])
        let height = text.boundingRect(with: NSSize(width: box.width - 16, height: box.height),
                                       options: .usesLineFragmentOrigin).height
        text.draw(with: NSRect(x: box.minX + 8, y: box.midY - height / 2, width: box.width - 16, height: height),
                  options: .usesLineFragmentOrigin)
    }
}

/// The guard's window: in front on every Space, and it never takes the keyboard from the program in use.
@MainActor
func makePanel(width: CGFloat, height: CGFloat) -> NSPanel {
    let panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: width, height: height),
                        styleMask: [.titled, .closable, .miniaturizable, .nonactivatingPanel],
                        backing: .buffered, defer: false)
    panel.title = "3ds-mcp guard"
    panel.hidesOnDeactivate = false
    panel.becomesKeyOnlyIfNeeded = true
    panel.isReleasedWhenClosed = false
    panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    return panel
}
