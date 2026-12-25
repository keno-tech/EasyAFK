import AppKit
import WebKit

/// One game's page on roblox.com, signed in as a saved account. Its Play button starts Roblox's own app,
/// where the user can complete a security check. Nothing here sees or answers a check.
@MainActor
final class PlayWindow: NSObject, NSWindowDelegate, WKNavigationDelegate {
    private static let link = "roblox-player"
    private let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 980, height: 740),
                                  styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
    private let view: WKWebView
    private let account: Account
    private let finish: (Result<Bool, Error>, String?) -> Void
    private var address: NSKeyValueObservation?
    private var done = false

    /// `finish` gets whether the Roblox app was opened, and the session the page ended with.
    init(account: Account, finish: @escaping (Result<Bool, Error>, String?) -> Void) {
        let settings = WKWebViewConfiguration()
        settings.websiteDataStore = .nonPersistent()
        view = WKWebView(frame: .zero, configuration: settings)
        self.account = account
        self.finish = finish
        super.init()
        view.navigationDelegate = self
        window.delegate = self
        window.isReleasedWhenClosed = false
        layout()
        address = view.observe(\.url, options: .initial) { [weak self] _, _ in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.window.title = "Security check for \(account.name) · " + (self.view.url?.host ?? "opening Roblox")
            }
        }
    }

    func open(place: Int64) async {
        for cookie in Roblox.cookies(for: account.session) {
            await view.configuration.websiteDataStore.httpCookieStore.setCookie(cookie)
        }
        view.load(URLRequest(url: Roblox.game(place)))
        window.center()
        // The dashboard's browser is in front, and macOS may ignore a plain activation request.
        window.level = .floating
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func layout() {
        let note = NSTextField(labelWithString: "Press Play, then complete the check in the Roblox app. \(account.name) joins in EasyAFK by itself.")
        note.textColor = .secondaryLabelColor
        note.lineBreakMode = .byTruncatingTail
        note.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        let bar = NSStackView(views: [note, NSView()])
        bar.edgeInsets = NSEdgeInsets(top: 8, left: 14, bottom: 8, right: 14)
        let stack = NSStackView(views: [view, bar])
        stack.orientation = .vertical
        stack.spacing = 0
        view.setContentHuggingPriority(.defaultLow, for: .vertical)
        for item in [view, bar] { item.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true }
        window.contentView = stack
        window.setContentSize(NSSize(width: 980, height: 740))
        window.contentMinSize = NSSize(width: 480, height: 420)
    }

    private func end(_ result: Result<Bool, Error>) {
        if done { return }
        done = true
        window.orderOut(nil)
        Task {
            let cookies = await view.configuration.websiteDataStore.httpCookieStore.allCookies()
            finish(result, cookies.first { $0.name == Roblox.cookieName && Roblox.owns($0.domain) }.flatMap { Roblox.clean($0.value) })
        }
    }

    func windowWillClose(_ notification: Notification) { end(.success(false)) }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction) async -> WKNavigationActionPolicy {
        guard let url = action.request.url, let scheme = url.scheme?.lowercased() else { return .cancel }
        if scheme == Self.link {
            // The link holds a one-time sign-in for the app, so it is never logged.
            if Roblox.owns(action.sourceFrame.securityOrigin.host) { start(url) }
            return .cancel
        }
        // This window is signed in, so it stays on Roblox. Frames inside a page may come from elsewhere.
        if action.targetFrame?.isMainFrame ?? true { return Roblox.isPage(url) ? .allow : .cancel }
        return ["https", "about", "blob", "data"].contains(scheme) || Roblox.isPage(url) ? .allow : .cancel
    }

    private func start(_ url: URL) {
        #if TESTING
        print("opened \(url.absoluteString)")
        end(.success(true))
        #else
        NSWorkspace.shared.open(url, configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
            let opened = error == nil
            Task { @MainActor in
                self?.end(opened ? .success(true) : .failure(Failure("Could not open the Roblox app. Install it from roblox.com and try again.")))
            }
        }
        #endif
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let code = (error as NSError).code
        // The page replaced its own navigation, or handed it to the Roblox app.
        if code == NSURLErrorCancelled || code == 102 { return }
        end(.failure(Failure("Could not open roblox.com. Check your connection and try again.")))
    }
}
