// The guard app (item mcp-357, GUARD-APP-PLAN 2, 3 and 6). Python decides every word and every rule: this file draws
// the lines of the engine host, sends back which button was clicked, and gets the owner's attention. Built by
// `3ds-mcp guardapp build`. The flag GUARD_TEST makes the tests' build, which is never installed.
//   (nothing)                          the app
//   probe                              one yes-button that prints every mouse event; it never starts a host
//   --picture <lines> <png> [--dark]   draws what those host lines ask for into a picture, without a window

import AppKit
import UserNotifications

private let showName = Notification.Name("org.threeds-mcp.guardapp.show")  // a second copy asks the first to the front
private let childVariables = ["HOME", "USER", "LOGNAME", "PATH", "LANG"]  // and no others
private let waitForBlue: TimeInterval = 1
private let answerLimit: TimeInterval = 2  // for the host's report of a click
private let takeOverLimit: TimeInterval = 6  // the host waits up to 3 s for unattended mode to let go
private let resultShown: TimeInterval = 3
private let silentWords = "NOT COUNTED. The guard did not answer."
private let ringEvery: TimeInterval = 15
private let ringAtMost: TimeInterval = 120
private let maxLineBytes = 1 << 20
private let yesIDs: Set<String> = ["allow_120", "allow_30", "give_120", "let_ask", "yes", "again", "unlock",
                                   "take_over", "restart", "sign", "switch_on", "try_again", "give_back",
                                   "go_on", "renew", "test_front", "test_kill", "test_wifi",
                                   "test_restart", "proof_yes", "save_again", "page_ok", "page_no", "page_n1", "page_n2", "page_o1"]  // wait for blue whatever the line says
private let width: CGFloat = 640

// MARK: the lines of the host

struct WireButton: Decodable {
    let id: String
    let label: String
    let yes: Bool?
    let place: String?

    var needsBlue: Bool { yes == true || yesIDs.contains(id) }
}

struct WireCard: Decodable {
    let id: Int
    let title: String?
    let body: String?
    let list: [String]?
    let left_s: Double?
    let ring: Bool?
    let buttons: [WireButton]?
    var picture: String? = nil
}

private struct WireState: Decodable {
    let page: WirePage?
    let headline: String
    let tone: String?
    let note: String?
    let more: Int?
    let card: WireCard?
}

private struct WireResult: Decodable {
    let card: Int
    let button: String
    let ok: Bool
    let text: String
}

private struct WireBye: Decodable { let neutral_sent: Bool }

private struct WireKind: Decodable { let t: String }

/// What the board shows now.
struct Face {
    var headline = "Starting the guard..."
    var tone = "calm"
    var note = ""
    var more = 0
    var card: WireCard?
    var result: (text: String, ok: Bool)?
    var refusal = ""
    var sending: (card: Int, button: String)?
    var page: WirePage?
}

// MARK: the state between the host and the board

/// Holds what the host said last and what the owner's last click is waiting for. No views here.
@MainActor
private final class Desk {
    private enum Over {
        case none
        case sending(card: WireCard?, id: Int, button: String, since: TimeInterval)
        case result(String, ok: Bool, since: TimeInterval)
    }

    private var said = Face()
    private var over = Over.none
    private var refusal = ""
    private var pageRefusal: (words: String, since: TimeInterval) = ("", 0)
    private var pageSent: [TimeInterval] = []  // the page's clicks that the host has not answered, oldest first
    private var askIDs: Set<String> = []
    var asks: (() -> Void)?  // a question that was not there before
    private var lostCards = 0  // the app's own cards have numbers below 0
    private(set) var leftSince: TimeInterval = 0  // when `left_s` of the card was told
    var send: (([String: Any]) -> Void)?
    var changed: (() -> Void)?
    var waits: ((WireCard) -> Void)?  // a card that rings
    var stays: (() -> Void)?  // the host refused to quit

    var face: Face {
        var face = said
        if !pageRefusal.words.isEmpty { face.page?.note = pageRefusal.words }
        face.refusal = refusal
        switch over {
        case .none:
            break
        case let .sending(card, id, button, _):
            face.card = card
            face.sending = (id, button)
        case let .result(text, ok, _):
            face.card = nil
            face.note = said.note
            face.result = (text, ok)
        }
        return face
    }

    func reset() {
        said = Face()
        over = .none
        refusal = ""
        pageRefusal = ("", 0)
        pageSent = []
        askIDs = []
        changed?()
    }

    /// One line of the host; true for its goodbye, with whether neutral went out.
    func take(_ line: Data) -> Bool? {
        let decoder = JSONDecoder()
        guard let kind = try? decoder.decode(WireKind.self, from: line) else { return nil }
        switch kind.t {
        case "state":
            guard let state = try? decoder.decode(WireState.self, from: line) else { return nil }
            said = Face(headline: state.headline, tone: state.tone ?? "calm", note: state.note ?? "",
                        more: state.more ?? 0, card: state.card, page: state.page)
            leftSince = now()
            let ids = Set(state.page?.askIDs ?? [])
            let new = !ids.subtracting(askIDs).isEmpty
            askIDs = ids
            changed?()
            if new { asks?() }
            if let card = state.card, card.ring == true { waits?(card) }
        case "result":
            guard let result = try? decoder.decode(WireResult.self, from: line) else { return nil }
            answered(result)
        case "stay":
            stays?()
        case "bye":
            return (try? decoder.decode(WireBye.self, from: line))?.neutral_sent ?? false
        default:
            break  // a newer host: ignored
        }
        return nil
    }

    private func answered(_ result: WireResult) {
        if result.card == pageID {  // the page shows its own note
            if !pageSent.isEmpty { pageSent.removeFirst() }
            if pageRefusal.words == silentWords { pageRefusal = ("", 0) }  // a late answer says what happened
            return
        }
        if case let .sending(_, id, button, _) = over, result.card != id || result.button != button { return }
        over = .result(result.text, ok: result.ok, since: now())
        changed?()
    }

    func click(card: Int, button: String) {
        refusal = ""
        over = .sending(card: face.card, id: card, button: button, since: now())
        send?(button == "stop" ? ["t": "stop"] : ["t": "click", "card": card, "button": button])
        changed?()
    }

    /// A click on the switches page: no "Sending..." card; the host's note says what came of it.
    func pageClick(_ button: String) {
        pageRefusal = ("", 0)
        pageSent.append(now())
        send?(["t": "click", "card": pageID, "button": button])
        changed?()
    }

    func pageRefused(_ verdict: Verdict) {
        // a page button never turns blue, so the card's words would not fit
        pageRefusal = (verdict == .tooEarly ? "Not counted. Wait a second, then click again." : verdict.words, now())
        changed?()
    }

    func refused(_ verdict: Verdict) {
        refusal = verdict.words
        changed?()
    }

    /// The host is gone: the app's own words, and Start again. `neutral`: nil while the packet is on its way.
    func lost(neutral: Bool?, clean: Bool) {
        if neutral == nil || clean { lostCards -= 1 }
        let words = switch neutral {
        case nil: "Sending neutral..."
        case true?: "Neutral was sent."
        case false?: "Neutral could not be sent. Look at the console."
        }
        let buttons = neutral == nil ? [] : [WireButton(id: "restart", label: "Start again", yes: true, place: "main")]
        let card = WireCard(id: lostCards, title: nil, body: words, list: nil, left_s: nil, ring: neutral != nil,
                            buttons: buttons)
        said = Face(headline: "The guard stopped.", tone: neutral == false ? "locked" : "warn", card: card)
        over = .none
        refusal = ""
        pageSent = []
        changed?()
        if neutral != nil { waits?(card) }
    }

    func tick() {
        if !pageRefusal.words.isEmpty && now() - pageRefusal.since >= resultShown {
            pageRefusal = ("", 0)
            changed?()
        }
        if let first = pageSent.first, now() - first >= answerLimit {
            pageSent = []
            pageRefusal = (silentWords, now())
            changed?()
        }
        switch over {
        case let .sending(_, _, button, since) where now() - since >= (button == "take_over" ? takeOverLimit : answerLimit):
            over = .result(silentWords, ok: false, since: now())
            changed?()
        case let .result(_, _, since) where now() - since >= resultShown:
            over = .none
            changed?()
        default:
            break
        }
    }
}

// MARK: the board

@MainActor
private func label(_ text: String, _ size: CGFloat, _ weight: NSFont.Weight,
                   _ color: NSColor = .labelColor) -> NSTextField {
    let field = NSTextField(wrappingLabelWithString: text)
    field.font = .systemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.isSelectable = false
    return field
}

private final class Flipped: NSView {
    override var isFlipped: Bool { true }
}

/// The whole content of the window: headline, one card, Stop.
@MainActor
private final class Board: NSView {
    private let ledger = Ledger()
    private var buttons: [String: ClickView] = [:]  // by card number and button id
    private let stopButton: ClickView
    private var face = Face()
    private var key = ""
    private var armedAt = now()
    private var headlineBox = NSRect.zero
    private var cardBox = NSRect.zero
    private var cardViews: [NSView] = []
    private var otherViews: [NSView] = []
    private var scroll: NSScrollView?
    private var lastLineSeen = true
    private var countdown: NSTextField?
    private let bar = NSProgressIndicator()
    private var fullLeft: Double = 0
    private var leftSince: TimeInterval = 0
    private var shookAt: TimeInterval = -10
    private var shownRefusal = ""
    var maxText: CGFloat = 520  // of the card's words before they scroll
    var maxHeight: CGFloat = 100_000  // of the whole board; the switches page scrolls to stay within it
    private lazy var page = PagePane(ledger: ledger)
    var pageClicked: ((String) -> Void)?
    var pageRefused: ((Verdict) -> Void)?
    var clicked: ((Int, String) -> Void)?
    var refused: ((Verdict) -> Void)?
    var entered: (() -> Void)?
    var resized: ((CGFloat) -> Void)?

    init() {
        stopButton = ClickView(id: "stop", label: "Stop", style: .stop, ledger: ledger)
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 200))
        stopButton.onPress = { [weak self] in self?.clicked?(0, "stop") }
        addSubview(stopButton)
        page.list.clicked = { [weak self] id in self?.pageClicked?(id) }
        page.list.refused = { [weak self] verdict in self?.pageRefused?(verdict) }
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                       owner: self))
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override var isFlipped: Bool { true }
    override func mouseEntered(with _: NSEvent) { entered?() }

    /// Questions stand at the top of the switches page.
    func scrollToAsks() { page.toTop() }

    /// The window appeared, came to the front or changed its card: the yes-buttons are grey for a second.
    func arm() {
        page.list.arm()
        armedAt = now()
        for button in buttons.values {
            button.readyAt = nil
            button.progress = 0
        }
    }

    /// Where each yes-button is; a shaking card's x does not count.
    private var yesPlaces: [String: NSRect] {
        buttons.filter { $0.value.isYes }.mapValues { button in
            NSRect(x: button.tag0, y: button.frame.minY, width: button.frame.width, height: button.frame.height)
        }
    }

    /// Fills the grey buttons, turns them blue, counts the question down and shakes.
    func tick() {
        page.list.tick()
        if !lastLineSeen, let scroll, let text = scroll.documentView {
            lastLineSeen = scroll.contentView.bounds.maxY >= text.frame.height - 2
        }
        let waited = min(1, (now() - armedAt) / waitForBlue)
        for button in buttons.values where button.isYes && button.readyAt == nil {
            button.progress = waited
            if waited >= 1 && lastLineSeen { button.readyAt = now() }
        }
        if let countdown, let left = face.card?.left_s {
            let rest = max(0, left - (now() - leftSince))
            countdown.stringValue = String(format: "No answer in %d:%02d counts as no", Int(rest) / 60, Int(rest) % 60)
            bar.doubleValue = fullLeft > 0 ? rest / fullLeft : 0
        }
        let shaking = now() - shookAt
        let offset = shaking < 0.45 ? sin(shaking * 45) * 12 * (1 - shaking / 0.45) : 0
        for view in cardViews { view.setFrameOrigin(NSPoint(x: view.tag0 + offset, y: view.frame.minY)) }
    }

#if GUARD_TEST
    /// A press by hand on a button of the switches page; false while it is grey or not there.
    func pressPageByHand(_ id: String) -> Bool {
        guard let button = page.list.button(id), !button.isYes || button.readyAt.map({ $0 < now() }) ?? false
        else { return false }
        press(button)
        return true
    }

    /// The height each button of the card is at.
    var rows: [String: Double] {
        Dictionary(uniqueKeysWithValues: buttons.values.map { ($0.id, Double($0.frame.minY)) })
    }

    func isBlue(_ card: Int, _ id: String) -> Bool {
        buttons["\(card)/\(id)"]?.readyAt.map { $0 < now() } ?? false
    }

    /// A press by hand on a button of the board as it is now, made here and never posted.
    func pressByHand(_ card: Int, _ id: String) {
        guard let button = buttons["\(card)/\(id)"] else { return }
        press(button)
    }

    private func press(_ button: ClickView) {
        button.seenForTest = true
        let middle = button.convert(NSPoint(x: button.bounds.midX, y: button.bounds.midY), to: nil)
        for down in [true, false] {
            guard let event = madeEvent(down: down, step: ["at": middle], button: button, time: now()) else { return }
            if down { button.mouseDown(with: event) } else { button.mouseUp(with: event) }
        }
    }

    /// As a picture shows it: blue, or grey with the bar half full.
    func pictureReady(_ ready: Bool) {
        page.list.pictureReady(ready)
        for button in buttons.values where button.isYes {
            button.readyAt = ready && lastLineSeen ? 0 : nil
            button.progress = 0.55
        }
    }
#endif

    /// Draw `face`. A card with another number or other buttons is a new card; the same one only gets new words.
    /// New words that move a yes-button grey it again, so a click aimed elsewhere does not count on it.
    func apply(_ face: Face, leftSince: TimeInterval) {
        let newKey = face.card.map { card in "\(card.id):" + (card.buttons ?? []).map(\.id).joined(separator: ",") }
            ?? ""
        let changedCard = newKey != key
        if changedCard {
            key = newKey
            buttons.values.forEach { $0.removeFromSuperview() }
            buttons = [:]
            fullLeft = face.card?.left_s ?? 0
            scroll = nil
            lastLineSeen = true
        }
        if !face.refusal.isEmpty && (face.refusal != shownRefusal || changedCard) { shookAt = now() }
        shownRefusal = face.refusal
        self.face = face
        self.leftSince = leftSince
        let readBefore = scroll?.contentView.bounds.origin ?? .zero
        let placesBefore = yesPlaces
        layoutAll()
        scroll?.contentView.scroll(to: readBefore)
        if changedCard || yesPlaces != placesBefore { arm() }
        needsDisplay = true
    }

    /// A press on a button that did not count shakes again, also with the same words.
    func shake() { shookAt = now() }

    private func place(_ view: NSView, x: CGFloat, y: CGFloat, width: CGFloat, height: CGFloat? = nil,
                       onCard: Bool = false) -> CGFloat {
        let wanted = height
            ?? (view as? NSTextField)?.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 10_000)).height
            ?? view.frame.height
        view.frame = NSRect(x: x, y: y, width: width, height: ceil(wanted))
        if view.superview == nil { addSubview(view) }
        if onCard {
            view.tag0 = x
            cardViews.append(view)
        } else {
            otherViews.append(view)
        }
        return y + ceil(wanted)
    }

    private func layoutAll() {
        for view in cardViews + otherViews where !(view is ClickView) { view.removeFromSuperview() }
        cardViews = []
        otherViews = []
        countdown = nil
        let margin: CGFloat = 24
        let inner = width - 2 * margin
        var y = margin

        let ink: NSColor = switch face.tone {
        case "run", "locked": .white
        case "warn": .black
        default: .labelColor
        }
        let headline = label(face.headline, 24, .bold, ink)
        headline.alignment = .center
        let end = place(headline, x: margin + 16, y: y + 16, width: inner - 32)
        headlineBox = NSRect(x: margin, y: y, width: inner, height: end + 16 - y)
        y = headlineBox.maxY + 12

        if !face.note.isEmpty {
            let note = label(face.note, face.card == nil && face.result == nil ? 18 : 15, .regular,
                             .secondaryLabelColor)
            note.alignment = .center
            y = place(note, x: margin, y: y, width: inner) + 12
        }

        cardBox = .zero
        if let result = face.result {
            let words = label(result.text, 30, .bold, result.ok ? .systemGreen : .systemRed)
            words.alignment = .center
            let end = place(words, x: margin + 24, y: y + 44, width: inner - 48)
            cardBox = NSRect(x: margin, y: y, width: inner, height: end + 44 - y)
            y = cardBox.maxY + 12
        } else if let card = face.card {
            y = layoutCard(card, at: y, margin: margin, inner: inner) + 12
        }
        y = layoutPage(at: y, margin: margin, inner: inner)

        stopButton.label = face.sending?.button == "stop" ? "Sending..." : "Stop"
        stopButton.muted = face.sending?.button == "stop"
        stopButton.frame = NSRect(x: margin, y: y + 4, width: inner, height: 48)
        let height = stopButton.frame.maxY + margin
        if height != frame.height {
            setFrameSize(NSSize(width: width, height: height))
            resized?(height)
        }
    }

    /// The switches: as high as they are, or as the screen leaves room for, then they scroll. Under them one line for
    /// what a click did, always as high, so that nothing moves when it comes.
    private func layoutPage(at top: CGFloat, margin: CGFloat, inner: CGFloat) -> CGFloat {
        guard let shown = face.page else {
            page.removeFromSuperview()
            return top
        }
        let noteHeight: CGFloat = 40
        let below = 8 + noteHeight + 4 + 48 + margin  // the note, then Stop
        let content = page.show(shown, width: inner)
        let height = min(content, max(180, maxHeight - top - below))
        if page.superview == nil { addSubview(page) }
        page.place(NSRect(x: margin, y: top, width: inner, height: height))
        let note = label(shown.note ?? "", 14, .semibold)
        note.alignment = .center
        note.maximumNumberOfLines = 2
        _ = place(note, x: margin, y: top + height + 8, width: inner, height: noteHeight)
        return top + height + 8 + noteHeight
    }

    /// The card's words (scrolling when too long for the screen), the countdown, "not counted" and the buttons.
    private func layoutCard(_ card: WireCard, at top: CGFloat, margin: CGFloat, inner: CGFloat) -> CGFloat {
        let x = margin + 20
        let room = inner - 40
        var y = top + 20
        var parts: [NSTextField] = []
        if let title = card.title, !title.isEmpty { parts.append(label(title, 20, .semibold)) }
        if let body = card.body, !body.isEmpty { parts.append(label(body, body.count > 300 ? 16 : 20, .regular)) }
        for item in card.list ?? [] { parts.append(label("\u{2022} " + item, 15, .regular)) }
        if face.more > 0 { parts.append(label("\(face.more) more waiting after this.", 15, .semibold)) }
        let words = Flipped()
        var used: CGFloat = 0
        if let path = card.picture, let image = NSImage(contentsOfFile: path), image.size.width > 0 {
            let shown = min(room - 16, image.size.width * 1.5)
            let height = ceil(shown * image.size.height / image.size.width)
            let view = NSImageView(frame: NSRect(x: 0, y: 0, width: shown, height: height))
            view.image = image
            view.imageScaling = .scaleProportionallyUpOrDown
            words.addSubview(view)
            used = height + 10
        }
        for part in parts {
            let height = ceil(part.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: room - 16, height: 10_000))
                .height ?? 0)
            part.frame = NSRect(x: 0, y: used, width: room - 16, height: height)
            words.addSubview(part)
            used += height + 10
        }
        used = max(0, used - 10)
        words.frame = NSRect(x: 0, y: 0, width: room - 16, height: used)
        // with the switches under the card, long words scroll sooner
        let textRoom = face.page == nil ? maxText : min(maxText, max(120, maxHeight - 620))
        if used > textRoom {
            let view = NSScrollView()
            view.drawsBackground = false
            view.hasVerticalScroller = true
            view.scrollerStyle = .legacy
            view.documentView = words
            if scroll == nil { lastLineSeen = false }
            scroll = view
            y = place(view, x: x, y: y, width: room, height: textRoom, onCard: true)
            let more = label("Scroll to the last line. Yes stays grey until then.", 13, .regular, .secondaryLabelColor)
            y = place(more, x: x, y: y + 4, width: room, onCard: true)
        } else if used > 0 {
            scroll = nil
            lastLineSeen = true
            y = place(words, x: x, y: y, width: room - 16, height: used, onCard: true)
        }

        if let left = card.left_s {
            fullLeft = max(fullLeft, left)
            let field = label(" ", 15, .medium, .secondaryLabelColor)
            countdown = field
            y = place(field, x: x, y: y + 16, width: room, onCard: true)
            bar.isIndeterminate = false
            bar.minValue = 0
            bar.maxValue = 1
            bar.doubleValue = fullLeft > 0 ? left / fullLeft : 0
            y = place(bar, x: x, y: y + 4, width: room, height: 8, onCard: true)
        }
        y = layoutButtons(card, at: used > 0 ? y + 20 : y, x: x, room: room)
        if !face.refusal.isEmpty {  // under the buttons: they do not move when it appears
            let refusal = label(face.refusal, 22, .bold, .systemOrange)
            refusal.alignment = .center
            y = place(refusal, x: x, y: y + 16, width: room, onCard: true)
        }
        cardBox = NSRect(x: margin, y: top, width: inner, height: y + 20 - top)
        return cardBox.maxY
    }

    /// `alone` has the left edge to itself; every other button is in the right part, one under the other. So no other
    /// yes-button is ever where Unlock is.
    private func layoutButtons(_ card: WireCard, at top: CGFloat, x: CGFloat, room: CGFloat) -> CGFloat {
        let aloneWidth: CGFloat = 170
        let right = x + aloneWidth + 26
        var y = top
        var low = top
        let hasAlone = (card.buttons ?? []).contains { $0.place == "alone" || $0.id == "unlock" }
        for wire in card.buttons ?? [] {
            let id = "\(card.id)/\(wire.id)"
            let alone = wire.place == "alone" || wire.id == "unlock"
            let style: ClickView.Style = !wire.needsBlue ? .plain : wire.place == "main" ? .main : .yes
            let button = buttons[id] ?? makeButton(id: id, card: card.id, wire: wire, style: style)
            let sending = face.sending.map { $0.card == card.id && $0.button == wire.id } ?? false
            button.label = sending ? (wire.id == "take_over" ? "Taking over..." : "Sending...") : wire.label
            button.muted = face.sending != nil
            let height: CGFloat = wire.place == "main" || hasAlone ? 56 : 44
            if alone {
                low = max(low, place(button, x: x, y: top, width: aloneWidth, height: height, onCard: true))
            } else {
                y = place(button, x: right, y: y, width: x + room - right, height: height, onCard: true) + 10
            }
        }
        return max(low, y - 10, top)
    }

    private func makeButton(id: String, card: Int, wire: WireButton, style: ClickView.Style) -> ClickView {
        let button = ClickView(id: wire.id, label: wire.label, style: style, ledger: ledger)
        button.onPress = { [weak self] in self?.clicked?(card, wire.id) }
        button.onRefused = { [weak self] verdict in
            self?.shake()
            self?.refused?(verdict)
        }
        buttons[id] = button
        return button
    }

    override func draw(_: NSRect) {
        NSColor.windowBackgroundColor.setFill()
        bounds.fill()
        let band: NSColor = switch face.tone {
        case "run": .systemGreen
        case "warn": .systemYellow
        case "locked": .systemRed
        default: .systemGray.withAlphaComponent(0.18)
        }
        band.setFill()
        NSBezierPath(roundedRect: headlineBox, xRadius: 14, yRadius: 14).fill()
        if cardBox.height > 0 {
            let shape = NSBezierPath(roundedRect: cardBox, xRadius: 14, yRadius: 14)
            NSColor.controlBackgroundColor.setFill()
            shape.fill()
            NSColor.separatorColor.setStroke()
            shape.stroke()
        }
    }
}

extension NSView {
    /// The x a card's view has when the card is not shaking.
    fileprivate var tag0: CGFloat {
        get { (identifier?.rawValue).flatMap(Double.init).map { CGFloat($0) } ?? frame.minX }
        set { identifier = NSUserInterfaceItemIdentifier(String(Double(newValue))) }
    }
}

// MARK: the host and `neutral`

private struct Config: Decodable {
    let v: Int
    let python: String
    let root: String

    /// The installed app runs only the program it was built for; the tests' build reads the file it is given.
    static func read(_ file: URL) -> Config? {
#if GUARD_TEST
        guard let data = try? Data(contentsOf: file),
              let config = try? JSONDecoder().decode(Config.self, from: data), config.v == 1
        else { return nil }
        return config
#else
        return Config(v: 1, python: bakedPython, root: bakedRoot)
#endif
    }

    /// `<python> -m threeds_mcp <arguments>`, a direct child, with the few variables a child may have.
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

/// One run of the engine host and its two pipes. `ended` is called once, after its last line.
@MainActor
private final class Host {
    private let process: Process
    private let input = Pipe()
    private let writer = DispatchQueue(label: "guard.host.writer")
    private var pending = Data()
    private var closed = false  // its output ended
    private var exited = false
    private var done = false
    var line: ((Data) -> Void)?
    var ended: (() -> Void)?

    init(_ config: Config) { process = config.process(["guardapp", "host"]) }

    func start() throws {
        let output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        output.fileHandleForReading.readabilityHandler = { @Sendable [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil }
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.received(data) } }
        }
        process.terminationHandler = { @Sendable [weak self] _ in
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.processEnded() } }
        }
        try process.run()
    }

    /// Never on the main thread, so a host that does not read cannot stop the window.
    func send(_ message: [String: Any]) {
        guard var data = try? JSONSerialization.data(withJSONObject: message, options: [.sortedKeys]) else { return }
        data.append(0x0A)
        let handle = input.fileHandleForWriting
        writer.async { [data] in try? handle.write(contentsOf: data) }  // a gone host is seen by its end
    }

    func close() {
        let handle = input.fileHandleForWriting
        writer.async { try? handle.close() }
    }

    func kill() {
        if process.isRunning { Darwin.kill(process.processIdentifier, SIGKILL) }
    }

    private func received(_ data: Data) {
        if data.isEmpty {
            closed = true
            finish()
            return
        }
        pending.append(data)
        while let end = pending.firstIndex(of: 0x0A) {
            let text = Data(pending[pending.startIndex..<end])
            pending = Data(pending[pending.index(after: end)...])
            line?(text)
        }
        if pending.count > maxLineBytes { pending = Data() }
    }

    private func processEnded() {
        exited = true
        finish()
        // something of the host's still holds the pipe: do not wait for it
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self] in
            MainActor.assumeIsolated { self?.finish(anyway: true) }
        }
    }

    private func finish(anyway: Bool = false) {
        guard !done, exited, closed || anyway else { return }
        done = true
        ended?()
    }
}

/// `3ds-mcp neutral`. It prints the console's address, so only its exit code is read. `then` gets whether it went out.
@MainActor
private func sendNeutral(_ config: Config?, then: @escaping @MainActor @Sendable (Bool) -> Void) {
    guard let process = config?.process(["neutral"]) else {
        then(false)
        return
    }
    process.terminationHandler = { @Sendable ended in
        let sent = ended.terminationReason == .exit && ended.terminationStatus == 0
        DispatchQueue.main.async { MainActor.assumeIsolated { then(sent) } }
    }
    do {
        try process.run()
    } catch {
        then(false)
        return
    }
    let number = process.processIdentifier
    DispatchQueue.global().asyncAfter(deadline: .now() + 10) { [weak process] in
        if process?.isRunning == true { kill(number, SIGKILL) }
    }
}

// MARK: the running app

@MainActor
private final class Guard: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let configFile: URL
    private let visible: Bool  // false in the tests: no window, no sound, no Dock icon
    private let desk = Desk()
    private let board = Board()
    private var panel: NSPanel?
    private var host: Host?
    private var goodbye: Bool?  // of this host: its goodbye said whether neutral went out
    private var quitting = false
    private var rungCard: Int?
    private var ringingSince: TimeInterval = 0
    private var rangAt: TimeInterval = 0
    private var attention: Int?
    private var wasSeen = false
    private var activity: NSObjectProtocol?
    private var timers: [Timer] = []
    private var ends: [Timer] = []  // the hard limits of a quit
#if GUARD_TEST
    var steps: [String] = []  // "press:<id>", "early:<id>", "hand:<id>" (by hand, once blue), "blue:<id>" (wait for it), "moved:<id>" (by hand, as soon as a note or "more" shows), "answered", "stop" or "quit", each done when it can be
#endif

    init(configFile: URL, visible: Bool) {
        self.configFile = configFile
        self.visible = visible
    }

    func start() {
        activity = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep,
                                                         reason: "The guard sends to the host a sign of life")
        desk.send = { [weak self] message in self?.host?.send(message) }
        desk.changed = { [weak self] in self?.draw() }
        desk.waits = { [weak self] card in self?.ring(card) }
        desk.asks = { [weak self] in self?.ringForAsk() }
        board.pageClicked = { [weak self] button in self?.clicked(pageID, button) }
        board.pageRefused = { [weak self] verdict in self?.desk.pageRefused(verdict) }
        desk.stays = { [weak self] in self?.stay() }
        board.clicked = { [weak self] card, button in self?.clicked(card, button) }
        board.refused = { [weak self] verdict in self?.desk.refused(verdict) }
        board.entered = { [weak self] in self?.quiet() }
        if visible { openWindow() }
        every(1.0 / 30) { [weak self] in self?.tick() }
        every(1) { [weak self] in self?.host?.send(["t": "alive"]) }  // from the main thread: it is not hung
        draw()
        startHost()
    }

    private func every(_ seconds: TimeInterval, _ work: @escaping @MainActor @Sendable () -> Void) {
        let timer = Timer(timeInterval: seconds, repeats: true) { _ in MainActor.assumeIsolated { work() } }
        RunLoop.main.add(timer, forMode: .common)  // also while a mouse button is held
        timers.append(timer)
    }

    private func openWindow() {
        let panel = makePanel(width: width, height: board.frame.height)
        panel.contentView = Flipped()
        panel.contentView?.addSubview(board)
        panel.delegate = self
        panel.center()
        if Bundle.main.bundleIdentifier != nil {
            panel.setFrameAutosaveName("guard")  // always in the same place
            let center = UNUserNotificationCenter.current()
            center.requestAuthorization(options: [.alert]) { @Sendable _, _ in }  // nothing depends on it
        }
        self.panel = panel
        let screenHeight = NSScreen.main?.visibleFrame.height ?? 800
        board.maxText = max(200, screenHeight - 430)
        board.maxHeight = screenHeight - 32  // the title bar
        board.resized = { [weak self] height in self?.fit(height) }
        let workspace = NSWorkspace.shared.notificationCenter
        workspace.addObserver(self, selector: #selector(woke), name: NSWorkspace.screensDidWakeNotification, object: nil)
        workspace.addObserver(self, selector: #selector(woke), name: NSWorkspace.didWakeNotification, object: nil)
        DistributedNotificationCenter.default().addObserver(self, selector: #selector(shownByAnother), name: showName,
                                                            object: nil, suspensionBehavior: .deliverImmediately)
        fit(board.frame.height)
        show()
    }

    /// The window as high as the board, its top left where it was, all of it on the screen.
    private func fit(_ height: CGFloat) {
        guard let panel else { return }
        let top = panel.frame.maxY
        var frame = panel.frameRect(forContentRect: NSRect(x: panel.frame.minX, y: 0, width: width, height: height))
        frame.origin.y = top - frame.height
        if let screen = panel.screen?.visibleFrame, frame.minY < screen.minY {
            frame.origin.y = min(screen.minY, screen.maxY - frame.height)
        }
        panel.setFrame(frame, display: true)
        if abs(panel.frame.maxY - top) > 0.5 { board.arm() }  // pushed up from the screen's edge: the buttons moved
    }

    /// In front on every Space; the keyboard stays where it is.
    private func show() {
        guard let panel else { return }
        if panel.isMiniaturized { panel.deminiaturize(nil) }
        panel.orderFrontRegardless()
        board.arm()
    }

    @objc private func shownByAnother() { show() }
    @objc private func woke() { board.arm() }
    func windowDidDeminiaturize(_: Notification) { board.arm() }

    func windowDidChangeOcclusionState(_: Notification) {
        let seen = panel?.occlusionState.contains(.visible) ?? false
        if seen && !wasSeen { board.arm() }
        wasSeen = seen
    }

    func applicationDidBecomeActive(_: Notification) { board.arm() }

    func applicationShouldHandleReopen(_: NSApplication, hasVisibleWindows _: Bool) -> Bool {
        show()
        return false
    }

    private func draw() {
        let face = desk.face
        board.apply(face, leftSince: desk.leftSince)
        if face.card?.ring != true && face.page?.askIDs.isEmpty != false && face.sending == nil && face.result == nil {
            rest()
        }
#if GUARD_TEST
        said(face)
#endif
    }

    private func tick() {
        desk.tick()
        board.tick()
        if let since = attentionSince, now() - since < ringAtMost, now() - rangAt >= ringEvery { sound() }
#if GUARD_TEST
        step()
#endif
    }

    // MARK: attention

    private var attentionSince: TimeInterval? { ringingSince > 0 ? ringingSince : nil }

    private func ring(_ card: WireCard) {
        guard visible, card.id != rungCard else { return }
        rungCard = card.id
        callOwner()
    }

    private func ringForAsk() {
        board.scrollToAsks()
        if visible { callOwner() }
    }

    private func callOwner() {
        ringingSince = now()
        panel?.level = .floating
        show()
        sound()
        attention = NSApp.requestUserAttention(.criticalRequest)
        NSApp.dockTile.badgeLabel = "1"
        guard Bundle.main.bundleIdentifier != nil else { return }
        let content = UNMutableNotificationContent()
        content.body = "Claude is waiting for you in the guard app"  // never the question: macOS keeps these
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: "waiting", content: content,
                                                                     trigger: nil))
    }

    private func sound() {
        rangAt = now()
        NSSound(named: "Glass")?.play()
    }

    /// The pointer is in the window: the owner saw it.
    private func quiet() {
        ringingSince = 0
        if let attention { NSApp.cancelUserAttentionRequest(attention) }
        attention = nil
    }

    /// Nothing waits any more.
    private func rest() {
        guard visible else { return }
        quiet()
        panel?.level = .normal
        NSApp.dockTile.badgeLabel = nil
    }

    // MARK: the host

    private func startHost() {
        goodbye = nil
        guard let config = Config.read(configFile) else {
            hostEnded()
            return
        }
        let host = Host(config)
        host.line = { [weak self] line in
            guard let self, let said = desk.take(line) else { return }
            goodbye = said
        }
        host.ended = { [weak self] in self?.hostEnded() }
        self.host = host
        do {
            try host.start()
        } catch {
            hostEnded()
        }
    }

    /// Without a goodbye the last button may still be held on the console: `neutral`, once.
    private func hostEnded() {
        host = nil
        if let goodbye {
            if quitting { leave() } else { desk.lost(neutral: goodbye, clean: true) }
            return
        }
        desk.lost(neutral: nil, clean: false)
        sendNeutral(Config.read(configFile)) { [weak self] sent in
            guard let self else { return }
            desk.lost(neutral: sent, clean: false)
            if quitting { leave() }
        }
    }

    private func clicked(_ card: Int, _ button: String) {
        if button == "quit" {
            NSApp.terminate(nil)
        } else if button == "restart" {
            desk.reset()
            startHost()
        } else if host != nil && card == pageID {
            desk.pageClick(button)
        } else if host != nil {
            desk.click(card: card, button: button)
        } else if button == "stop" {  // no host: Stop still sends neutral
            desk.lost(neutral: nil, clean: false)
            sendNeutral(Config.read(configFile)) { [weak self] sent in self?.desk.lost(neutral: sent, clean: false) }
        }
    }

    // MARK: quit

    /// The host ends first: asked, then its pipe closed, then killed.
    func applicationShouldTerminate(_: NSApplication) -> NSApplication.TerminateReply {
        guard let running = host else { return .terminateNow }
        if quitting { return .terminateLater }
        quitting = true
        running.send(["t": "quit"])
        after(5) { [weak running] in running?.close() }
        after(8) { [weak running] in running?.kill() }
        after(10) { [weak self] in self?.leave() }  // the last limit: the app ends
        return .terminateLater
    }

    /// Once, in the common run loop modes: the wait for a quit runs a loop of its own.
    private func after(_ seconds: TimeInterval, _ work: @escaping @MainActor @Sendable () -> Void) {
        let timer = Timer(timeInterval: seconds, repeats: false) { _ in MainActor.assumeIsolated { work() } }
        RunLoop.main.add(timer, forMode: .common)
        ends.append(timer)
    }

    private func stopEnds() {
        ends.forEach { $0.invalidate() }
        ends = []
    }

    /// The host keeps running (its password window is open): the quit is taken back.
    private func stay() {
        guard quitting else { return }
        stopEnds()
        quitting = false
        NSApp.reply(toApplicationShouldTerminate: false)
    }

    private func leave() {
        guard quitting else { return }
        stopEnds()
        quitting = false
        host = nil
        NSApp.reply(toApplicationShouldTerminate: true)
    }

#if GUARD_TEST
    private var lastSaid = ""

    private func said(_ face: Face) {
        let card = face.card
        let all: [String: Any] = [
            "headline": face.headline, "tone": face.tone, "note": face.note, "card": card?.id ?? NSNull(),
            "body": card?.body ?? "", "buttons": (card?.buttons ?? []).map(\.label), "result": face.result?.text ?? "",
            "sending": face.sending?.button ?? "", "refusal": face.refusal, "rows": board.rows,
            "page_note": face.page?.note ?? "",
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: all, options: [.sortedKeys]) else { return }
        let text = String(decoding: data, as: UTF8.self)
        if text != lastSaid {
            lastSaid = text
            print(text)
        }
    }

    /// A counted click, without a mouse: the judge of real events has its own test.
    private func step() {
        guard let next = steps.first else { return }
        let face = desk.face
        if next == "quit" {
            steps.removeFirst()
            NSApp.terminate(nil)
        } else if next == "stop" {
            steps.removeFirst()
            clicked(0, "stop")
        } else if face.sending == nil, let card = face.card,
                  card.buttons?.contains(where: { "early:" + $0.id == next }) == true {
            steps.removeFirst()
            board.pressByHand(card.id, String(next.dropFirst(6)))
        } else if next.hasPrefix("page:") {
            if board.pressPageByHand(String(next.dropFirst(5))) { steps.removeFirst() }
        } else if next == "answered" {
            if face.sending == nil && face.result != nil { steps.removeFirst() }
        } else if next.hasPrefix("blue:"), let card = face.card,
                  board.isBlue(card.id, String(next.dropFirst(5))) {
            steps.removeFirst()
        } else if next.hasPrefix("moved:"), !face.note.isEmpty || face.more > 0, let card = face.card {
            steps.removeFirst()
            board.pressByHand(card.id, String(next.dropFirst(6)))
        } else if face.sending == nil, next.hasPrefix("hand:"), let card = face.card,
                  board.isBlue(card.id, String(next.dropFirst(5))) {
            steps.removeFirst()
            board.pressByHand(card.id, String(next.dropFirst(5)))
        } else if face.sending == nil, let card = face.card,
                  card.buttons?.contains(where: { "press:" + $0.id == next }) == true {
            steps.removeFirst()
            clicked(card.id, String(next.dropFirst(6)))
        }
    }
#endif
}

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

// MARK: start

/// True when no other copy holds the lock beside `configFile`; the lock is held until this program ends.
private func onlyCopy(_ configFile: URL) -> Bool {
    let folder = configFile.deletingLastPathComponent()
    try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
                                             attributes: [.posixPermissions: 0o700])
    let path = folder.appendingPathComponent("guardapp.lock").path
    let descriptor = open(path, O_RDWR | O_CREAT | O_CLOEXEC, 0o600)
    return descriptor < 0 || flock(descriptor, LOCK_EX | LOCK_NB) == 0  // no lock file: run; the host claims too
}

private func installedConfig() -> URL {
    // The password database's home, not HOME as whoever started the app set it; the children get the same one.
    if let directory = getpwuid(getuid())?.pointee.pw_dir { setenv("HOME", directory, 1) }
    let home = ProcessInfo.processInfo.environment["HOME"] ?? NSHomeDirectory()
    return URL(fileURLWithPath: home).appendingPathComponent(".local/state/3ds-mcp/guardapp.json")
}

@MainActor
private func mainMenu() -> NSMenu {
    let menu = NSMenu()
    let item = NSMenuItem()
    let sub = NSMenu()
    sub.addItem(withTitle: "Quit 3ds-mcp guard", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
    item.submenu = sub
    menu.addItem(item)
    return menu
}

/// The host lines in `file`, drawn into a PNG. Lines {"t":"picture","do":...} add what only the app knows:
/// press:<id>, refuse, grey, low_screen, lost or lost_failed.
@MainActor
private func picture(_ file: URL, _ png: URL, dark: Bool) -> Int32 {
    NSApplication.shared.setActivationPolicy(.prohibited)
    guard let text = try? String(contentsOf: file, encoding: .utf8) else { return 2 }
    let desk = Desk()
    let board = Board()
    var ready = true
    for line in text.split(separator: "\n") {
        let data = Data(line.utf8)
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return 2 }
        guard object["t"] as? String == "picture", let what = object["do"] as? String else {
            _ = desk.take(data)
            continue
        }
        if what.hasPrefix("press:") {
            desk.click(card: desk.face.card?.id ?? 0, button: String(what.dropFirst(6)))
        } else if what == "refuse" {
            desk.refused(.tooEarly)
            ready = false
        } else if what == "low_screen" {
            board.maxText = 200  // the words scroll, as a long question does on a small screen
            board.maxHeight = 775  // the switches too: a 1440 x 900 screen less the bars
        } else if what == "grey" {
            ready = false
        } else if what == "lost" || what == "lost_failed" {
            desk.lost(neutral: what == "lost", clean: false)
        }
    }
    NSApplication.shared.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
    board.appearance = NSApplication.shared.appearance
    board.apply(desk.face, leftSince: now())
    board.tick()
#if GUARD_TEST
    board.pictureReady(ready)
#else
    _ = ready
#endif
    board.layoutSubtreeIfNeeded()
    guard let image = board.bitmapImageRepForCachingDisplay(in: board.bounds) else { return 1 }
    board.cacheDisplay(in: board.bounds, to: image)
    guard let data = image.representation(using: .png, properties: [:]),
          (try? data.write(to: png)) != nil else { return 1 }
    return 0
}

@main
@MainActor
private enum Main {
    private static var probe: Probe?
    private static var running: Guard?

    static func main() {
        setvbuf(stdout, nil, _IOLBF, 0)
        signal(SIGPIPE, SIG_IGN)  // a host that is gone makes the write fail, not the app
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments.isEmpty {
            run(installedConfig(), visible: true)
        } else if arguments == ["probe"] {
            runProbe()
        } else if arguments.first == "--picture", arguments.count == 3 || arguments.dropFirst(3) == ["--dark"] {
            exit(picture(URL(fileURLWithPath: arguments[1]), URL(fileURLWithPath: arguments[2]),
                         dark: arguments.count == 4))
        }
#if GUARD_TEST
        test(arguments)
#endif
        exit(2)
    }

    private static func run(_ configFile: URL, visible: Bool, then: (Guard) -> Void = { _ in }) {
        if !onlyCopy(configFile) {  // bring the first one to the front and end
            DistributedNotificationCenter.default().postNotificationName(showName, object: nil, userInfo: nil,
                                                                         deliverImmediately: true)
            exit(0)
        }
        let application = NSApplication.shared
        application.setActivationPolicy(visible ? .regular : .prohibited)
        if visible { application.mainMenu = mainMenu() }
        let delegate = Guard(configFile: configFile, visible: visible)
        running = delegate
        application.delegate = delegate
        // the build ends a running copy with SIGTERM: as Quit, so the host ends first
        signal(SIGTERM, SIG_IGN)
        let terminated = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        // from the run loop, not from this block of the main queue: the quit waits in a loop of its own, and the host's
        // lines come by that queue
        terminated.setEventHandler {
            RunLoop.main.perform(inModes: [.common]) { MainActor.assumeIsolated { NSApp.terminate(nil) } }
            CFRunLoopWakeUp(CFRunLoopGetMain())
        }
        terminated.resume()
        then(delegate)
        delegate.start()
        application.run()
    }

    private static func runProbe() {
        let application = NSApplication.shared
        application.setActivationPolicy(.accessory)
        let window = Probe()
        probe = window
        window.start()
        DispatchQueue.main.asyncAfter(deadline: .now() + 600) { exit(0) }
        application.run()
    }

#if GUARD_TEST
    /// `--run <config> <seconds> [steps...]`: the app without a window against the config's host; it prints what it
    /// would show. `--events <file>`: see `eventsTest`. `--where`: the installed app's settings file and the HOME of
    /// its children. Returns for anything else.
    private static func test(_ arguments: [String]) {
        if arguments.count >= 3, arguments[0] == "--run", let seconds = Double(arguments[2]) {
            DispatchQueue.main.asyncAfter(deadline: .now() + seconds) { exit(0) }
            run(URL(fileURLWithPath: arguments[1]), visible: false) { $0.steps = Array(arguments.dropFirst(3)) }
            exit(0)
        } else if arguments == ["--where"] {  // reads and writes nothing
            print(installedConfig().path)
            print(Config(v: 1, python: "", root: "/").process([]).environment?["HOME"] ?? "")
            exit(0)
        } else if arguments.count == 2, arguments[0] == "--events" {
            exit(eventsTest(URL(fileURLWithPath: arguments[1])))
        }
    }
#endif
}

#if GUARD_TEST
/// Real yes-buttons without a window, and the events of a JSON list: {"button": n, "do": "blue" | "grey" | "down" |
/// "up" | "ax", "source": pid, "number": n, "inside": bool, "button_time": "before" | "after", "seen": bool, "window":
/// "none"}. "seen" is what the button finds from this step on; a button first named with "window": "none" asks for
/// itself, as the installed app does. Prints one line per step: "pressed", a verdict or "nothing".
@MainActor
private func eventsTest(_ file: URL) -> Int32 {
    NSApplication.shared.setActivationPolicy(.prohibited)
    guard let data = try? Data(contentsOf: file),
          let steps = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] else { return 2 }
    let ledger = Ledger()
    var buttons: [Int: ClickView] = [:]
    var happened = "nothing"
    var blueAt: [Int: TimeInterval] = [:]
    for step in steps {
        let index = step["button"] as? Int ?? 0
        let button = buttons[index] ?? {
            let button = ClickView(id: "yes", label: "Yes", style: .main, ledger: ledger)
            button.frame = NSRect(x: 0, y: 0, width: 200, height: 60)
            button.seenForTest = step["window"] as? String == "none" ? nil : true
            button.onPress = { happened = "pressed" }
            button.onRefused = { happened = $0.rawValue }
            buttons[index] = button
            return button
        }()
        happened = "nothing"
        if let seen = step["seen"] as? Bool { button.seenForTest = seen }
        switch step["do"] as? String {
        case "blue":
            blueAt[index] = now()
            button.readyAt = blueAt[index]
        case "grey":
            button.readyAt = nil
        case "ax":
            if button.accessibilityPerformPress() { happened = "pressed" }
            if button.isAccessibilitySelectorAllowed(#selector(NSAccessibilityProtocol.accessibilityPerformPress)) {
                happened = "offers a press"
            }
        case let kind:
            let before = step["button_time"] as? String == "before"
            guard let event = madeEvent(down: kind == "down", step: step, button: button,
                                        time: before ? (blueAt[index] ?? now()) - 0.5 : now() + 0.001)
            else { return 1 }
            if kind == "down" { button.mouseDown(with: event) } else { button.mouseUp(with: event) }
        }
        print(happened)
    }
    return 0
}

/// A mouse event as the system would hand it over, made here and never posted.
@MainActor
private func madeEvent(down: Bool, step: [String: Any], button: ClickView, time: TimeInterval) -> NSEvent? {
    func make(_ point: CGPoint) -> CGEvent? {
        CGEvent(mouseEventSource: nil, mouseType: down ? .leftMouseDown : .leftMouseUp, mouseCursorPosition: point,
                mouseButton: .left)
    }
    guard let zero = make(.zero).flatMap(NSEvent.init(cgEvent:)) else { return nil }
    let inside = step["inside"] as? Bool ?? true
    // In the window's own numbers, from below.
    let wanted = step["at"] as? NSPoint ?? NSPoint(x: inside ? 100 : 500, y: 30)
    guard let event = make(CGPoint(x: wanted.x - zero.locationInWindow.x, y: zero.locationInWindow.y - wanted.y))
    else { return nil }
    event.setIntegerValueField(.eventSourceUnixProcessID, value: Int64(step["source"] as? Int ?? 0))
    event.setIntegerValueField(.mouseEventNumber, value: Int64(step["number"] as? Int ?? 1))
    event.timestamp = CGEventTimestamp(time * 1_000_000_000)
    return NSEvent(cgEvent: event)
}
#endif
