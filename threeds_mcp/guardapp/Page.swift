// The switches page of the guard app (item mcp-357, TOGGLES-PLAN 6). Python decides every row, word and button: this file
// draws the rows and sends back which button was clicked. A yes-button is judged as on a card (ClickView) and is grey for
// a second after it shows or moves.

import AppKit

let pageID = 2_000_000_000  // the "card" of a click on the page

struct WirePageButton: Decodable {
    let id: String
    let label: String
    let yes: Bool
    let picked: Bool
    let off: Bool
}

struct WireRow: Decodable {
    let kind: String  // head, text, alert, big, buttons, switch, ask, chat
    let text: String
    let buttons: [WirePageButton]
}

struct WirePage: Decodable {
    var note: String?
    let rows: [WireRow]

    /// One name per question that waits.
    var askIDs: [String] { rows.filter { $0.kind == "ask" }.compactMap { $0.buttons.first?.id } }
}

private let gap: CGFloat = 6
private let pad: CGFloat = 8

/// The rows, top to bottom.
@MainActor
final class PageList: NSView {
    private struct Shown {
        let view: ClickView
        var armedAt: TimeInterval
    }

    private let ledger: Ledger
    private var shown: [String: Shown] = [:]  // by button id
    private var words: [NSTextField] = []
    private var boxes: [(NSRect, NSColor)] = []
    private var lines: [CGFloat] = []
    var clicked: ((String) -> Void)?
    var refused: ((Verdict) -> Void)?

    init(ledger: Ledger) {
        self.ledger = ledger
        super.init(frame: .zero)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override var isFlipped: Bool { true }

    func button(_ id: String) -> ClickView? { shown[id]?.view }

    func arm() {
        for id in shown.keys {
            shown[id]?.armedAt = now()
            guard let view = shown[id]?.view, view.style == .yes else { continue }
            view.readyAt = nil
            view.progress = 0
        }
    }

    func tick() {
        for each in shown.values where each.view.style == .yes && each.view.readyAt == nil {
            let waited = min(1, now() - each.armedAt)
            each.view.progress = waited
            if waited >= 1 { each.view.readyAt = now() }
        }
    }

#if GUARD_TEST
    /// As a picture shows it: ready, or grey with the bar half full.
    func pictureReady(_ ready: Bool) {
        for each in shown.values where each.view.style == .yes {
            each.view.readyAt = ready ? 0 : nil
            each.view.progress = 0.55
        }
    }
#endif

    /// Draw `rows` in `width`; returns the height they take. A button that is new or has moved is grey again.
    func show(_ rows: [WireRow], width: CGFloat) -> CGFloat {
        words.forEach { $0.removeFromSuperview() }
        words = []
        boxes = []
        lines = []
        var kept: Set<String> = []
        var y: CGFloat = 0
        for row in rows { y = draw(row, at: y, width: width, kept: &kept) }
        for (id, each) in shown where !kept.contains(id) {
            each.view.removeFromSuperview()
            shown[id] = nil
        }
        setFrameSize(NSSize(width: width, height: y + pad))
        needsDisplay = true
        return y + pad
    }

    private func text(_ string: String, _ size: CGFloat, _ weight: NSFont.Weight, _ color: NSColor) -> NSTextField {
        let field = NSTextField(wrappingLabelWithString: string)
        field.font = .systemFont(ofSize: size, weight: weight)
        field.textColor = color
        field.isSelectable = false
        words.append(field)
        addSubview(field)
        return field
    }

    private func height(_ field: NSTextField, width: CGFloat) -> CGFloat {
        ceil(field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 10_000)).height ?? 0)
    }

    /// The first line of a row in its own size, the further lines smaller under it.
    private func block(_ string: String, x: CGFloat, y: CGFloat, width: CGFloat, size: CGFloat,
                       weight: NSFont.Weight, color: NSColor, rest: NSColor = .secondaryLabelColor) -> CGFloat {
        let parts = string.split(separator: "\n", maxSplits: 1).map(String.init)
        var bottom = y
        for (index, part) in parts.enumerated() {
            let field = text(part, index == 0 ? size : 13, index == 0 ? weight : .regular, index == 0 ? color : rest)
            let tall = height(field, width: width)
            field.frame = NSRect(x: x, y: bottom, width: width, height: tall)
            bottom += tall + 1
        }
        return bottom
    }

    /// As wide as the picked, biggest form of the label, so no button moves when another one is picked.
    private func wide(_ button: WirePageButton, pad: CGFloat = 20) -> CGFloat {
        let font = NSFont.systemFont(ofSize: 20, weight: .bold)
        let size = ("\u{25CF} " + button.label as NSString).size(withAttributes: [.font: font])
        return max(44, ceil(size.width) + pad)
    }

    private func put(_ button: WirePageButton, frame: NSRect, kept: inout Set<String>) {
        let style: ClickView.Style = button.picked ? .main : button.yes ? .yes : .plain
        let label = button.picked ? "\u{25CF} " + button.label : button.label
        var each: Shown
        if let old = shown[button.id], old.view.style == style {
            each = old
        } else {
            shown[button.id]?.view.removeFromSuperview()
            let view = ClickView(id: button.id, label: label, style: style, ledger: ledger)
            let id = button.id
            if !button.picked { view.onPress = { [weak self] in self?.clicked?(id) } }
            view.onRefused = { [weak self] verdict in self?.refused?(verdict) }
            if button.picked { view.readyAt = 0 }  // where the switch stands: solid at once
            addSubview(view)
            each = Shown(view: view, armedAt: now())
        }
        if each.view.label != label { each.view.label = label }
        each.view.quiet = !button.picked  // only the picked one is blue
        each.view.muted = button.off
        if each.view.frame != frame {
            each.view.frame = frame
            each.armedAt = now()
            if style == .yes {
                each.view.readyAt = nil
                each.view.progress = 0
            }
        }
        shown[button.id] = each
        kept.insert(button.id)
    }

    /// The buttons side by side, their right edge at `right`. What does not fit in `room` goes on a further
    /// line: a button is never narrower than its label. Returns the bottom of the last line.
    @discardableResult
    private func strip(_ buttons: [WirePageButton], right: CGFloat, y: CGFloat, height: CGFloat, room: CGFloat,
                       equal: Bool = false, kept: inout Set<String>) -> CGFloat {
        var widths = buttons.map { wide($0) }
        if equal { widths = widths.map { _ in widths.max() ?? 0 } }
        var rows: [[Int]] = [[]]
        var used: CGFloat = 0
        for (index, width) in widths.enumerated() {
            if !rows[rows.count - 1].isEmpty && used + gap + width > room {
                rows.append([])
                used = 0
            }
            used += (rows[rows.count - 1].isEmpty ? 0 : gap) + width
            rows[rows.count - 1].append(index)
        }
        var top = y
        for row in rows {
            var x = right - row.reduce(gap * CGFloat(max(0, row.count - 1))) { $0 + widths[$1] }
            for index in row {
                put(buttons[index], frame: NSRect(x: x, y: top, width: widths[index], height: height), kept: &kept)
                x += widths[index] + gap
            }
            top += height + gap
        }
        return top - gap
    }

    private func draw(_ row: WireRow, at top: CGFloat, width: CGFloat, kept: inout Set<String>) -> CGFloat {
        let room = width - 2 * pad
        let right = width - pad
        let taken = row.buttons.reduce(0) { $0 + wide($1) } + gap * CGFloat(max(0, row.buttons.count - 1))
        switch row.kind {
        case "head":
            lines.append(top + 8)
            return block(row.text.uppercased(), x: pad, y: top + 16, width: room, size: 13, weight: .heavy,
                         color: .secondaryLabelColor) + 4
        case "text":
            return block(row.text, x: pad, y: top + 2, width: room, size: 13, weight: .regular,
                         color: .secondaryLabelColor) + 4
        case "alert":
            let end = block(row.text, x: pad + 8, y: top + 10, width: room - 16, size: 15, weight: .semibold,
                            color: .labelColor)
            boxes.append((NSRect(x: 1, y: top + 3, width: width - 2, height: end + 7 - top - 3), .systemOrange))
            return end + 12
        case "ask":
            let end = block(row.text, x: pad + 8, y: top + 12, width: room - 16, size: 15, weight: .semibold,
                            color: .labelColor, rest: .labelColor)
            let low = strip(row.buttons, right: right - 8, y: end + 8, height: 40, room: room - 16, equal: true,
                            kept: &kept)
            boxes.append((NSRect(x: 1, y: top + 3, width: width - 2, height: low + 10 - top - 3), .systemBlue))
            return low + 16
        default:
            let big = row.kind == "big"
            let tall: CGFloat = big ? 44 : 34
            let beside = row.buttons.isEmpty ? room : room - taken - 12
            let under = beside < 170  // too little room beside the buttons: they go on their own line
            let end = block(row.text, x: pad, y: top + 8, width: under ? room : beside,
                            size: big ? 20 : 15, weight: big ? .bold : .regular, color: .labelColor)
            if row.buttons.isEmpty { return end + 6 }
            if under {
                return strip(row.buttons, right: right, y: row.text.isEmpty ? top + 2 : end + 4, height: tall,
                             room: room, kept: &kept) + 6
            }
            let low = strip(row.buttons, right: right, y: top + 4, height: tall, room: room, kept: &kept)
            return max(end, low) + 6
        }
    }

    override func draw(_: NSRect) {
        for (box, color) in boxes {
            let shape = NSBezierPath(roundedRect: box, xRadius: 10, yRadius: 10)
            color.withAlphaComponent(0.12).setFill()
            shape.fill()
            color.setStroke()
            shape.stroke()
        }
        NSColor.separatorColor.setFill()
        for y in lines { NSRect(x: pad, y: y, width: bounds.width - 2 * pad, height: 1).fill() }
    }
}

/// The list in its own scroll view, on a panel like a card's.
@MainActor
final class PagePane: NSView {
    let list: PageList
    private let scroll = NSScrollView()

    init(ledger: Ledger) {
        list = PageList(ledger: ledger)
        super.init(frame: .zero)
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.scrollerStyle = .legacy
        scroll.autohidesScrollers = false
        scroll.documentView = list
        addSubview(scroll)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }

    override var isFlipped: Bool { true }

    /// Draws the rows for a pane of `width`; returns the pane's height that would show them all.
    func show(_ page: WirePage, width: CGFloat) -> CGFloat {
        let scroller = NSScroller.scrollerWidth(for: .regular, scrollerStyle: .legacy)
        return list.show(page.rows, width: width - 8 - scroller) + 8
    }

    /// A pane that moved on the board moved its buttons: they are grey again.
    func place(_ box: NSRect) {
        if box.origin != frame.origin { list.arm() }
        let read = scroll.contentView.bounds.origin
        frame = box
        scroll.frame = bounds.insetBy(dx: 4, dy: 4)
        list.scroll(NSPoint(x: 0, y: min(read.y, max(0, list.frame.height - scroll.frame.height))))
        scroll.tile()
        scroll.reflectScrolledClipView(scroll.contentView)  // the scroll bar shows that there is more
        needsDisplay = true
    }

    func toTop() { list.scroll(.zero) }

    override func draw(_: NSRect) {
        let shape = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 14, yRadius: 14)
        NSColor.controlBackgroundColor.setFill()
        shape.fill()
        NSColor.separatorColor.setStroke()
        shape.stroke()
    }
}
