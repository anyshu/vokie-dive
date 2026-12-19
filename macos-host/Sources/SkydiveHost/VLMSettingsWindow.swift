import AppKit
import Foundation
import WebKit

@MainActor
final class VLMSettingsWindow: NSObject, WKUIDelegate, NSWindowDelegate {
    static let shared = VLMSettingsWindow()

    private var window: NSWindow?
    private var webView: WKWebView?
    private var editMenuInstalled = false

    private override init() {
        super.init()
    }

    func show(url: URL) {
        ensureEditMenuForClipboardShortcuts()

        if window == nil {
            buildWindow()
        }
        guard let window, let webView else { return }

        var req = URLRequest(url: url)
        req.cachePolicy = .reloadIgnoringLocalCacheData
        webView.load(req)

        if !window.isVisible {
            window.center()
        }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()
    }

    private func buildWindow() {
        let size = NSSize(width: 980, height: 700)
        let obsidian = NSColor(calibratedRed: 0.027, green: 0.035, blue: 0.059, alpha: 1.0) // #07090F
        let win = NSWindow(
            contentRect: NSRect(origin: .zero, size: size),
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        win.title = "Vokie Dive · Neural Control Center"
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.appearance = NSAppearance(named: .darkAqua)
        win.backgroundColor = obsidian
        win.isOpaque = false
        win.minSize = NSSize(width: 780, height: 540)
        win.isReleasedWhenClosed = false
        win.level = .floating
        win.collectionBehavior = [.moveToActiveSpace]
        win.delegate = self

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        let wv = WKWebView(frame: NSRect(origin: .zero, size: size), configuration: config)
        wv.autoresizingMask = [.width, .height]
        wv.uiDelegate = self
        wv.setValue(false, forKey: "drawsBackground")
        if #available(macOS 12.0, *) {
            wv.underPageBackgroundColor = obsidian
        }
        win.contentView = wv

        window = win
        webView = wv
    }

    /// Ensures Cmd+C / Cmd+V / Cmd+X / Cmd+A / Cmd+Z work inside the native dialog
    /// even when running with `.accessory` activation policy.
    private func ensureEditMenuForClipboardShortcuts() {
        guard !editMenuInstalled else { return }
        editMenuInstalled = true

        let mainMenu = NSApp.mainMenu ?? NSMenu()
        let hasEdit = mainMenu.items.contains { $0.submenu?.title == "Edit" }
        if !hasEdit {
            let editMenuItem = NSMenuItem()
            let editMenu = NSMenu(title: "Edit")
            editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
            editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
            editMenu.addItem(NSMenuItem.separator())
            editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
            editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
            editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
            editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
            editMenuItem.submenu = editMenu
            mainMenu.addItem(editMenuItem)
            NSApp.mainMenu = mainMenu
        }
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        let alert = NSAlert()
        alert.messageText = "Vokie Dive"
        alert.informativeText = message
        alert.alertStyle = .warning
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        if let win = window {
            alert.beginSheetModal(for: win) { resp in
                completionHandler(resp == .alertFirstButtonReturn)
            }
        } else {
            completionHandler(alert.runModal() == .alertFirstButtonReturn)
        }
    }

    func windowWillClose(_ notification: Notification) {
        // Keep instance alive for instant reopen; release focus cleanly
        window?.orderOut(nil)
    }
}
