import Cocoa
import CoreGraphics
import ScreenCaptureKit
import Vision

struct BoxItem: Encodable {
    let t: String
    let x: Double
    let y: Double
    let w: Double
    let h: Double
    let selfMsg: Bool
}

struct Badge: Encodable {
    let x: Double
    let y: Double
    let count: Int
}

struct AgentError: Error, LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

func fail(_ message: String) -> AgentError { AgentError(message: message) }

func axPoint(_ el: AXUIElement, _ key: String) -> CGPoint? {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &ref) == .success,
          let value = ref, AXValueGetType(value as! AXValue) == .cgPoint else { return nil }
    var p = CGPoint.zero
    AXValueGetValue(value as! AXValue, .cgPoint, &p)
    return p
}

func axSize(_ el: AXUIElement, _ key: String) -> CGSize? {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &ref) == .success,
          let value = ref, AXValueGetType(value as! AXValue) == .cgSize else { return nil }
    var s = CGSize.zero
    AXValueGetValue(value as! AXValue, .cgSize, &s)
    return s
}

func axBool(_ el: AXUIElement, _ key: String) -> Bool {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &ref) == .success else { return false }
    return (ref as? Bool) ?? false
}

func axTitle(_ el: AXUIElement) -> String {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, kAXTitleAttribute as CFString, &ref) == .success else { return "" }
    return (ref as? String) ?? ""
}

func wechatApp() -> NSRunningApplication? {
    NSRunningApplication.runningApplications(withBundleIdentifier: "com.tencent.xinWeChat").first
}

func activateWeChat(pid: pid_t, axWin: AXUIElement?) {
    if let app = NSRunningApplication(processIdentifier: pid) {
        app.activate(options: [.activateAllWindows])
    }
    if let win = axWin { AXUIElementPerformAction(win, kAXRaiseAction as CFString) }
    usleep(280_000)
}

func findAXWindow(pid: pid_t) -> AXUIElement? {
    let axApp = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(axApp, 1.2)
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &ref) == .success,
          let wins = ref as? [AXUIElement] else { return nil }
    for w in wins where axTitle(w).contains("微信") { return w }
    return wins.first
}

func mainAXWindow() -> (AXUIElement, CGRect)? {
    guard let app = wechatApp() else { return nil }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.2)
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &ref) == .success,
          let wins = ref as? [AXUIElement] else { return nil }
    var fallback: (AXUIElement, CGRect)? = nil
    for w in wins {
        let pos = axPoint(w, "AXPosition") ?? .zero
        let size = axSize(w, "AXSize") ?? .zero
        guard size.width >= 360, size.height >= 260 else { continue }
        let frame = CGRect(origin: pos, size: size)
        if axTitle(w) == "微信" { return (w, frame) }
        if fallback == nil { fallback = (w, frame) }
    }
    return fallback
}

func dialogAXFrame() -> CGRect? {
    guard let app = wechatApp() else { return nil }
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(axApp, 1.0)
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &ref) == .success,
          let wins = ref as? [AXUIElement] else { return nil }
    for w in wins {
        var sub: CFTypeRef?
        AXUIElementCopyAttributeValue(w, kAXSubroleAttribute as CFString, &sub)
        if ((sub as? String) ?? "") == "AXDialog" {
            let pos = axPoint(w, "AXPosition") ?? .zero
            let size = axSize(w, "AXSize") ?? .zero
            if size.width >= 180 && size.height >= 150 { return CGRect(origin: pos, size: size) }
        }
    }
    return nil
}

func withTimeout<T>(_ seconds: Double, _ op: @escaping () async throws -> T) async throws -> T {
    try await withThrowingTaskGroup(of: T.self) { group in
        group.addTask { try await op() }
        group.addTask {
            try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
            throw fail("窗口响应超时，请保持微信窗口可见后重试")
        }
        guard let result = try await group.next() else { throw fail("窗口无响应") }
        group.cancelAll()
        return result
    }
}

final class WindowCache {
    static let shared = WindowCache()
    var scw: SCWindow?
    var frame: CGRect = .zero
    var pid: pid_t = 0
    var lastRefresh: TimeInterval = 0
}

func clampFrameToScreen(_ axWin: AXUIElement, _ frame: CGRect) -> CGRect {
    let primaryH = NSScreen.screens.first?.frame.height ?? 1080
    var target: NSScreen? = nil
    var bestArea: CGFloat = -1
    for screen in NSScreen.screens {
        let vf = screen.visibleFrame
        let tl = CGRect(x: vf.minX, y: primaryH - vf.maxY, width: vf.width, height: vf.height)
        let inter = tl.intersection(frame)
        let area = inter.isNull ? 0 : inter.width * inter.height
        if area > bestArea { bestArea = area; target = screen }
    }
    guard let screen = target else { return frame }
    let vf = screen.visibleFrame
    let safe = CGRect(x: vf.minX + 8, y: primaryH - vf.maxY + 8, width: vf.width - 16, height: vf.height - 16)
    if safe.contains(frame) { return frame }
    let w = min(frame.width, safe.width), h = min(frame.height, safe.height)
    let x = min(max(frame.minX, safe.minX), safe.maxX - w)
    let y = min(max(frame.minY, safe.minY), safe.maxY - h)
    if w != frame.width || h != frame.height {
        var size = CGSize(width: w, height: h)
        if let sv = AXValueCreate(.cgSize, &size) {
            AXUIElementSetAttributeValue(axWin, kAXSizeAttribute as CFString, sv)
            usleep(120_000)
        }
    }
    if x != frame.minX || y != frame.minY {
        var pos = CGPoint(x: x, y: y)
        if let pv = AXValueCreate(.cgPoint, &pos) {
            AXUIElementSetAttributeValue(axWin, kAXPositionAttribute as CFString, pv)
            usleep(120_000)
        }
    }
    let np = axPoint(axWin, "AXPosition") ?? CGPoint(x: x, y: y)
    let ns = axSize(axWin, "AXSize") ?? CGSize(width: w, height: h)
    return CGRect(origin: np, size: ns)
}

func resolveWindow(force: Bool = false) async throws -> (SCWindow, CGRect, pid_t) {
    guard let app = wechatApp() else { throw fail("微信未运行") }
    let pid = app.processIdentifier
    guard let (axWin, rawFrame) = mainAXWindow() else {
        throw fail("未找到微信主窗口，请先打开微信主窗口")
    }
    if axBool(axWin, kAXMinimizedAttribute as String) {
        throw fail("微信主窗口已最小化，请恢复窗口后重试")
    }
    // ScreenCaptureKit hangs on windows extending outside the display; pull it back on-screen first.
    let frame = clampFrameToScreen(axWin, rawFrame)
    let cache = WindowCache.shared
    let same = cache.scw != nil && cache.pid == pid
        && abs(cache.frame.minX - frame.minX) < 2 && abs(cache.frame.minY - frame.minY) < 2
        && abs(cache.frame.width - frame.width) < 2 && abs(cache.frame.height - frame.height) < 2
    if same && !force {
        return (cache.scw!, frame, pid)
    }
    let content = try await withTimeout(4) { try await SCShareableContent.current }
    let candidates = content.windows.filter {
        $0.owningApplication?.processID == pid && $0.windowLayer == 0 && $0.frame.width >= 300 && $0.frame.height >= 200
    }
    let cx = frame.midX, cy = frame.midY
    guard let scw = candidates.min(by: {
        let d0 = abs($0.frame.width - frame.width) + abs($0.frame.height - frame.height)
        let d1 = abs($1.frame.width - frame.width) + abs($1.frame.height - frame.height)
        if abs(d0 - d1) > 8 { return d0 < d1 }
        return hypot($0.frame.midX - cx, $0.frame.midY - cy) < hypot($1.frame.midX - cx, $1.frame.midY - cy)
    }) else {
        throw fail("未找到可捕获的微信主窗口")
    }
    cache.scw = scw
    cache.frame = frame
    cache.pid = pid
    cache.lastRefresh = Date().timeIntervalSince1970
    return (scw, frame, pid)
}

func locateDialog() async throws -> (SCWindow, CGRect) {
    guard let app = wechatApp(), let frame = dialogAXFrame() else { throw fail("未找到搜索窗口") }
    let content = try await withTimeout(4) { try await SCShareableContent.current }
    let pid = app.processIdentifier
    let candidates = content.windows.filter { $0.owningApplication?.processID == pid && $0.frame.width >= 180 }
    let cx = frame.midX, cy = frame.midY
    guard let scw = candidates.min(by: {
        hypot($0.frame.midX - cx, $0.frame.midY - cy) < hypot($1.frame.midX - cx, $1.frame.midY - cy)
    }) else { throw fail("未找到可捕获的搜索浮层") }
    return (scw, frame)
}

func capture(_ win: SCWindow, frame: CGRect, rect: CGRect?) async throws -> CGImage {
    let filter = SCContentFilter(desktopIndependentWindow: win)
    let config = SCStreamConfiguration()
    config.showsCursor = false
    if let rect, rect.width >= 20, rect.height >= 20 {
        config.sourceRect = rect
        config.width = max(1, Int(rect.width))
        config.height = max(1, Int(rect.height))
    } else {
        config.width = max(1, Int(frame.width))
        config.height = max(1, Int(frame.height))
    }
    do {
        return try await withTimeout(4) { try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config) }
    } catch {
        // Window may have moved or resized between AX lookup and capture; refresh once and retry.
        let (fresh, _, _) = try await resolveWindow(force: true)
        let retryFilter = SCContentFilter(desktopIndependentWindow: fresh)
        return try await withTimeout(4) { try await SCScreenshotManager.captureImage(contentFilter: retryFilter, configuration: config) }
    }
}

func findBadges(cg: CGImage, pointW: Double, pointH: Double, scale: Double) -> [Badge] {
    guard let data = cg.dataProvider?.data, let ptr = CFDataGetBytePtr(data) else { return [] }
    let bpp = cg.bitsPerPixel / 8
    let bgra = cg.bitmapInfo.contains(.byteOrder32Little)
    let ri = bgra ? 2 : 0, bi = bgra ? 0 : 2
    let bytesPerRow = cg.bytesPerRow
    let minX = Int(78.0 * scale)
    let maxX = min(Int(min(pointW, 122.0) * scale), cg.width)
    let minY = Int(20.0 * scale)
    let maxY = min(Int((pointH - 40.0) * scale), cg.height)
    var buckets: [Int: Int] = [:]
    var y = max(0, minY)
    while y < maxY {
        var x = max(0, minX)
        while x < maxX {
            let off = y * bytesPerRow + x * bpp
            let r = Int(ptr[off + ri]), g = Int(ptr[off + 1]), b = Int(ptr[off + bi])
            if r > 190 && g < 110 && b < 110 {
                buckets[y / max(1, Int(4 * scale)), default: 0] += 1
            }
            x += 1
        }
        y += 1
    }
    let keys = buckets.keys.sorted()
    var groups: [[Int]] = []
    for k in keys {
        if let last = groups.last, k - last.last! <= 1 { groups[groups.count - 1].append(k) } else { groups.append([k]) }
    }
    let step = max(1, Int(4 * scale))
    var out: [Badge] = []
    for g in groups {
        let total = g.reduce(0) { $0 + buckets[$1, default: 0] }
        guard total >= 10 else { continue }
        let yStart = Double(g.first! * step) / scale
        let yEnd = Double((g.last! + 1) * step) / scale
        out.append(Badge(x: 100.0, y: (yStart + yEnd) / 2.0, count: total))
    }
    return out
}

func greenRatio(_ cg: CGImage, x: Double, y: Double, w: Double, h: Double, scale: Double) -> Double {
    guard let data = cg.dataProvider?.data, let ptr = CFDataGetBytePtr(data) else { return 0 }
    let bpp = cg.bitsPerPixel / 8
    let bgra = cg.bitmapInfo.contains(.byteOrder32Little)
    let ri = bgra ? 2 : 0, bi = bgra ? 0 : 2
    let bpr = cg.bytesPerRow
    let x0 = max(0, Int((x - 3) * scale)), x1 = min(cg.width, Int((x + w + 3) * scale))
    let y0 = max(0, Int(y * scale)), y1 = min(cg.height, Int((y + h) * scale))
    var total = 0, green = 0
    let step = 3
    var yy = y0
    while yy < y1 {
        var xx = x0
        while xx < x1 {
            total += 1
            let off = yy * bpr + xx * bpp
            let r = Int(ptr[off + ri]), g = Int(ptr[off + 1]), b = Int(ptr[off + bi])
            if g > 95 && g > r + 50 && g > b + 25 { green += 1 }
            xx += step
        }
        yy += step
    }
    return total > 0 ? Double(green) / Double(total) : 0
}

func ocrItems(_ cg: CGImage, pointW: Double, offsetX: Double = 0, offsetY: Double = 0, withSelf: Bool = true) -> [BoxItem] {
    let req = VNRecognizeTextRequest()
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = true
    let handler = VNImageRequestHandler(cgImage: cg, options: [:])
    try? handler.perform([req])
    let scale = Double(cg.width) / max(1, pointW)
    var items: [BoxItem] = []
    for obs in (req.results ?? []) {
        guard let cand = obs.topCandidates(1).first else { continue }
        let b = obs.boundingBox
        let ix = (b.origin.x * Double(cg.width)) / scale
        let iy = ((1.0 - b.origin.y - b.size.height) * Double(cg.height)) / scale
        let iw = (b.size.width * Double(cg.width)) / scale
        let ih = (b.size.height * Double(cg.height)) / scale
        let sx = ((ix + offsetX) * 10).rounded() / 10
        let sy = ((iy + offsetY) * 10).rounded() / 10
        let sw = (iw * 10).rounded() / 10
        let sh = (ih * 10).rounded() / 10
        let isSelf = withSelf && sy > 50 && greenRatio(cg, x: ix, y: iy, w: iw, h: ih, scale: scale) > 0.12
        items.append(BoxItem(t: cand.string, x: sx, y: sy, w: sw, h: sh, selfMsg: isSelf))
    }
    return items
}

func postClick(_ p: CGPoint) {
    let src = CGEventSource(stateID: .hidSystemState)
    let move = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: p, mouseButton: .left)
    let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: p, mouseButton: .left)
    let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: p, mouseButton: .left)
    for e in [move, down, up] {
        e?.setIntegerValueField(.mouseEventClickState, value: 1)
        e?.setIntegerValueField(.mouseEventButtonNumber, value: 0)
        e?.post(tap: .cghidEventTap)
    }
    usleep(60_000)
}

func postKey(_ code: CGKeyCode, flags: CGEventFlags = []) {
    let src = CGEventSource(stateID: .hidSystemState)
    let down = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: true)
    down?.flags = flags
    let up = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false)
    up?.flags = flags
    down?.post(tap: .cghidEventTap)
    usleep(25_000)
    up?.post(tap: .cghidEventTap)
}

func windowDict(_ frame: CGRect) -> [String: Any] {
    ["x": frame.origin.x, "y": frame.origin.y, "w": frame.width, "h": frame.height]
}

func runCommand(_ cmd: String, _ args: [String]) async -> [String: Any] {
    do {
        switch cmd {
        case "request":
            let screen = CGRequestScreenCaptureAccess()
            return ["ok": true, "screenPreflight": screen, "axTrusted": AXIsProcessTrusted()]
        case "status":
            var dict: [String: Any] = [
                "ok": true,
                "axTrusted": AXIsProcessTrusted(),
                "screenPreflight": CGPreflightScreenCaptureAccess(),
                "running": wechatApp() != nil,
            ]
            if let (_, frame) = mainAXWindow() { dict["window"] = windowDict(frame) }
            return dict
        case "watch":
            let (win, frame, _) = try await resolveWindow()
            let strip = CGRect(x: 0, y: 0, width: min(240, frame.width), height: frame.height)
            let cg = try await capture(win, frame: frame, rect: strip)
            let scale = Double(cg.width) / max(1, strip.width)
            let badges = findBadges(cg: cg, pointW: strip.width, pointH: strip.height, scale: scale)
            let bdata = try JSONEncoder().encode(badges)
            let bobj = (try JSONSerialization.jsonObject(with: bdata)) as? [[String: Any]] ?? []
            let chatTabGreen = greenRatio(cg, x: 10, y: 100, w: 45, h: 50, scale: scale)
            return ["ok": true, "window": windowDict(frame), "width": frame.width, "height": frame.height, "badges": bobj, "chatTabActive": chatTabGreen > 0.02]
        case "scan":
            let (win, frame, _) = try await resolveWindow()
            let cropX = args.count >= 1 ? max(0, Double(args[0]) ?? 0) : 0
            let rect: CGRect? = cropX > 1 ? CGRect(x: cropX, y: 0, width: max(20, frame.width - cropX), height: frame.height) : nil
            let cg = try await capture(win, frame: frame, rect: rect)
            if args.count >= 2 && !args[1].isEmpty {
                try? NSBitmapImageRep(cgImage: cg).representation(using: .png, properties: [:])?
                    .write(to: URL(fileURLWithPath: args[1]))
            }
            let pointW = rect?.width ?? frame.width
            let items = ocrItems(cg, pointW: pointW, offsetX: cropX, offsetY: 0, withSelf: true)
            let itemsObj = (try JSONSerialization.jsonObject(with: JSONEncoder().encode(items))) as? [[String: Any]] ?? []
            var dict: [String: Any] = ["ok": true, "window": windowDict(frame), "width": frame.width, "height": frame.height, "items": itemsObj]
            if cropX <= 1 {
                let badges = findBadges(cg: cg, pointW: frame.width, pointH: frame.height, scale: Double(cg.width) / max(1, frame.width))
                let bdata = try JSONEncoder().encode(badges)
                dict["badges"] = (try JSONSerialization.jsonObject(with: bdata)) as? [[String: Any]] ?? []
            }
            return dict
        case "click":
            let (_, frame, pid) = try await resolveWindow()
            activateWeChat(pid: pid, axWin: findAXWindow(pid: pid))
            let x = Double(args.count >= 1 ? args[0] : "0") ?? 0
            let y = Double(args.count >= 2 ? args[1] : "0") ?? 0
            postClick(CGPoint(x: frame.origin.x + x, y: frame.origin.y + y))
            return ["ok": true]
        case "scrollTop":
            let (_, frame, pid) = try await resolveWindow()
            activateWeChat(pid: pid, axWin: findAXWindow(pid: pid))
            let pt = CGPoint(x: frame.origin.x + 150, y: frame.origin.y + min(300, frame.height / 2))
            let src = CGEventSource(stateID: .hidSystemState)
            CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left)?.post(tap: .cghidEventTap)
            usleep(60_000)
            for _ in 0..<3 {
                CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 1, wheel1: 800, wheel2: 0, wheel3: 0)?.post(tap: .cghidEventTap)
                usleep(60_000)
            }
            return ["ok": true]
        case "clickDialog":
            let (_, frame) = try await locateDialog()
            let x = Double(args.count >= 1 ? args[0] : "0") ?? 0
            let y = Double(args.count >= 2 ? args[1] : "0") ?? 0
            postClick(CGPoint(x: frame.origin.x + x, y: frame.origin.y + y))
            usleep(350_000)
            return ["ok": true]
        case "search":
            let text = args.joined(separator: " ")
            guard let app = wechatApp(), !text.isEmpty else { return ["ok": false, "error": "微信未运行或关键词为空"] }
            activateWeChat(pid: app.processIdentifier, axWin: findAXWindow(pid: app.processIdentifier))
            if dialogAXFrame() == nil {
                postKey(3, flags: .maskCommand)
                usleep(420_000)
            }
            if dialogAXFrame() == nil { return ["ok": false, "error": "未打开搜索浮层"] }
            let pb = NSPasteboard.general
            let old = pb.string(forType: .string)
            postKey(0, flags: .maskCommand)
            usleep(50_000)
            pb.clearContents(); pb.setString(text, forType: .string)
            usleep(60_000)
            postKey(9, flags: .maskCommand)
            usleep(550_000)
            if let old { pb.clearContents(); pb.setString(old, forType: .string) }
            let (dlg, dlgFrame) = try await locateDialog()
            let cg = try await capture(dlg, frame: dlgFrame, rect: nil)
            let items = ocrItems(cg, pointW: dlgFrame.width, offsetX: 0, offsetY: 0, withSelf: false)
            let itemsObj = (try JSONSerialization.jsonObject(with: JSONEncoder().encode(items))) as? [[String: Any]] ?? []
            return ["ok": true, "width": dlgFrame.width, "height": dlgFrame.height, "items": itemsObj]
        case "paste":
            guard args.count >= 3 else { return ["ok": false, "error": "缺少文本"] }
            let (_, frame, pid) = try await resolveWindow()
            activateWeChat(pid: pid, axWin: findAXWindow(pid: pid))
            let x = Double(args[0]) ?? 0, y = Double(args[1]) ?? 0
            let text = args[2...].joined(separator: " ")
            let pb = NSPasteboard.general
            let old = pb.string(forType: .string)
            postClick(CGPoint(x: frame.origin.x + x, y: frame.origin.y + y))
            usleep(140_000)
            postKey(0, flags: .maskCommand)
            usleep(50_000)
            pb.clearContents(); pb.setString(text, forType: .string)
            usleep(70_000)
            postKey(9, flags: .maskCommand)
            usleep(200_000)
            if let old { pb.clearContents(); pb.setString(old, forType: .string) }
            return ["ok": true]
        case "send":
            guard args.count >= 3 else { return ["ok": false, "error": "缺少文本"] }
            let (_, frame, pid) = try await resolveWindow()
            activateWeChat(pid: pid, axWin: findAXWindow(pid: pid))
            let x = Double(args[0]) ?? 0, y = Double(args[1]) ?? 0
            let text = args[2...].joined(separator: " ")
            let pb = NSPasteboard.general
            let old = pb.string(forType: .string)
            let pt = CGPoint(x: frame.origin.x + x, y: frame.origin.y + y)
            postClick(pt)
            usleep(140_000)
            postKey(0, flags: .maskCommand)
            usleep(50_000)
            pb.clearContents(); pb.setString(text, forType: .string)
            usleep(70_000)
            postKey(9, flags: .maskCommand)
            usleep(180_000)
            postKey(36)
            usleep(200_000)
            if let old { pb.clearContents(); pb.setString(old, forType: .string) }
            // Move the cursor away so input hints/tooltips cannot be mistaken for chat messages.
            let away = CGPoint(x: frame.origin.x + frame.width * 0.5, y: frame.origin.y + frame.height * 0.35)
            CGEvent(mouseEventSource: CGEventSource(stateID: .hidSystemState), mouseType: .mouseMoved, mouseCursorPosition: away, mouseButton: .left)?.post(tap: .cghidEventTap)
            usleep(60_000)
            return ["ok": true]
        case "key":
            let name = args.first ?? "esc"
            if name == "enter" { postKey(36) } else if name == "esc" { postKey(53) }
            return ["ok": true]
        default:
            return ["ok": false, "error": "unknown command"]
        }
    } catch {
        return ["ok": false, "error": error.localizedDescription]
    }
}

func writeLine(_ obj: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: obj),
       let line = String(data: data, encoding: .utf8) {
        FileHandle.standardOutput.write((line + "\n").data(using: .utf8)!)
    }
}

@main
struct Main {
    static func main() async {
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        let args = Array(CommandLine.arguments.dropFirst())
        let cmd = args.first ?? "status"
        if cmd == "daemon" {
            // Persistent worker: one long-lived process avoids per-poll process start and window lookup.
            while let line = readLine(strippingNewline: true) {
                if line.isEmpty { continue }
                guard let data = line.data(using: .utf8),
                      let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { continue }
                let id = obj["id"] ?? 0
                let sub = obj["cmd"] as? String ?? "status"
                let subArgs = (obj["args"] as? [Any])?.map { "\($0)" } ?? []
                var out = await runCommand(sub, subArgs)
                out["id"] = id
                writeLine(out)
            }
            return
        }
        let out = await runCommand(cmd, Array(args.dropFirst()))
        writeLine(out)
    }
}
