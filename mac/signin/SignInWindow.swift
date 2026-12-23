import AppKit
import WebKit

/// Roblox's own sign-in page in a private window. EasyAFK reads only the session it ends with, not the password.
@MainActor
final class SignInWindow: NSObject, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    private let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 880, height: 740),
                                  styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
    private let view: WKWebView
    private let finish: (Result<Account, Error>?) -> Void
    private var rejected: String?
    private var address: NSKeyValueObservation?
    private var popups: [(window: NSWindow, address: NSKeyValueObservation)] = []
    private var done = false

    /// `finish` gets nil if the user closes the window.
    init(finish: @escaping (Result<Account, Error>?) -> Void) {
        let settings = WKWebViewConfiguration()
        settings.websiteDataStore = .nonPersistent()
        view = WKWebView(frame: .zero, configuration: settings)
        self.finish = finish
        super.init()
        view.navigationDelegate = self
        view.uiDelegate = self
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.title = "Sign in to Roblox"
        layout()
        // Show the address, so a page that is not Roblox can be recognized.
        address = view.observe(\.url) { [weak self] _, _ in
            MainActor.assumeIsolated {
                guard let self, let url = self.view.url else { return }
                self.window.title = "Sign in to Roblox · " + (url.host ?? "") + url.path
            }
        }
    }

    func open() {
        view.load(URLRequest(url: Roblox.signIn))
        window.center()
        // The dashboard's browser is in front, and macOS may ignore a plain activation request.
        window.level = .floating
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)
        Task { await watch() }
    }

    private func layout() {
        let note = NSTextField(labelWithString: "This is Roblox's own page. EasyAFK never sees your password.")
        note.textColor = .secondaryLabelColor
        let paste = NSButton(title: "Paste session…", target: self, action: #selector(pasteSession))
        let bar = NSStackView(views: [note, NSView(), paste])
        bar.edgeInsets = NSEdgeInsets(top: 8, left: 14, bottom: 8, right: 14)
        let stack = NSStackView(views: [view, bar])
        stack.orientation = .vertical
        stack.spacing = 0
        view.setContentHuggingPriority(.defaultLow, for: .vertical)
        for item in [view, bar] { item.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true }
        window.contentView = stack
        window.setContentSize(NSSize(width: 880, height: 740))
        window.contentMinSize = NSSize(width: 480, height: 420)
    }

    private func end(_ result: Result<Account, Error>?) {
        if done { return }
        done = true
        finish(result)
    }

    private func watch() async {
        while !done {
            try? await Task.sleep(for: .seconds(1))
            let cookies = await view.configuration.websiteDataStore.httpCookieStore.allCookies()
            guard let value = cookies.first(where: { $0.name == Roblox.cookieName && Roblox.owns($0.domain) })?.value,
                  let session = Roblox.clean(value), session != rejected else { continue }
            do { end(.success(try await Roblox.identify(session))) }
            // Not signed in yet, for example while a verification step is open.
            catch is SessionRejected { rejected = session }
            catch { end(.failure(error)) }
        }
    }

    @objc private func pasteSession() { askSession(problem: nil) }

    private func askSession(problem: String?) {
        let alert = NSAlert()
        alert.messageText = "Paste session"
        alert.informativeText = problem
            ?? "Paste the account's \(Roblox.cookieName) value. Anyone who has it can use the account, so never share it."
        let box = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        box.setAccessibilityLabel("Session value")
        alert.accessoryView = box
        alert.addButton(withTitle: "Save account")
        alert.addButton(withTitle: "Cancel")
        alert.window.initialFirstResponder = box
        alert.beginSheetModal(for: window) { [weak self] answer in
            guard let self, answer == .alertFirstButtonReturn else { return }
            guard let session = Roblox.clean(box.stringValue) else { return self.askSession(problem: "That is not a session value.") }
            Task {
                do { self.end(.success(try await Roblox.identify(session))) }
                catch { if !self.done { self.askSession(problem: error.localizedDescription) } }
            }
        }
    }

    func windowWillClose(_ notification: Notification) { end(nil) }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let code = (error as NSError).code
        // The page replaced its own navigation, or handed it to something else.
        if code == NSURLErrorCancelled || code == 102 { return }
        end(.failure(Failure("Could not open the Roblox sign-in page. Check your connection and try again.")))
    }

    // "Sign in with Apple" and similar open a popup that reports back to the page behind it.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        let page = WKWebView(frame: .zero, configuration: configuration)
        page.uiDelegate = self
        let popup = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 560, height: 680),
                             styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: false)
        popup.isReleasedWhenClosed = false
        popup.contentView = page
        popup.level = window.level
        popups.append((popup, page.observe(\.url, options: .initial) { [weak popup] page, _ in
            MainActor.assumeIsolated { popup?.title = page.url?.host ?? "Sign in" }
        }))
        popup.center()
        popup.makeKeyAndOrderFront(nil)
        return page
    }

    func webViewDidClose(_ webView: WKWebView) {
        popups.first { $0.window.contentView === webView }?.window.close()
        popups.removeAll { $0.window.contentView === webView }
    }
}
