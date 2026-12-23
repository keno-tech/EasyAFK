// Saved Roblox accounts for the Mac dashboard.
//   list          print accounts as JSON, without sessions
//   add           open the sign-in window, save the account and print it
//   session ID    check a saved session with Roblox and print it, for launch.py only
//   remove ID     forget a saved account
// Exit codes: 0 done, 1 failed with a message on stderr, 3 session rejected, 130 cancelled.
import AppKit

setvbuf(stdout, nil, _IOFBF, 0)

#if TESTING
let store = Store(folder: URL(fileURLWithPath: ProcessInfo.processInfo.environment["TEST_FOLDER"]!),
                  service: ProcessInfo.processInfo.environment["TEST_SERVICE"]!)
#else
let store = Store(folder: FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/EasyAFK"),
                  service: "EasyAFK saved accounts")
#endif

func quit(_ code: Int32, _ message: String = "") -> Never {
    fflush(stdout)
    if !message.isEmpty { FileHandle.standardError.write(Data((message + "\n").utf8)) }
    exit(code)
}

func show(_ value: Any) throws {
    print(String(decoding: try JSONSerialization.data(withJSONObject: value, options: .sortedKeys), as: UTF8.self))
}

// IDs are text, because JavaScript numbers cannot hold every 64-bit value.
func summary(_ account: Account) -> [String: Any] {
    ["id": String(account.id), "name": account.name, "expired": account.expired]
}

/// Add an account, or update the saved one with the same user ID.
func put(_ account: Account) throws {
    try store.update { $0.filter { $0.id != account.id } + [account] }
}

func session(_ id: Int64) async throws -> String {
    guard let saved = try store.update().first(where: { $0.id == id }) else { throw SessionRejected() }
    // Only change an entry that is still there. The user may have removed it meanwhile.
    func replace(_ account: Account) throws {
        try store.update { $0.map { $0.id == id && $0.session == saved.session ? account : $0 } }
    }
    do {
        let current = try await Roblox.identify(saved.session)
        guard current.id == id else { throw Failure("Roblox returned a different account.") }
        try replace(current)
        return current.session
    } catch let error as SessionRejected {
        var old = saved
        old.expired = true
        try replace(old)
        throw error
    }
}

@MainActor
func addWithWindow() {
    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    // Without an Edit menu, Command-V does nothing.
    let menu = NSMenu(), appItem = NSMenuItem(), editItem = NSMenuItem()
    appItem.submenu = NSMenu()
    appItem.submenu!.addItem(withTitle: "Quit", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
    editItem.submenu = NSMenu(title: "Edit")
    for (title, action, key) in [("Cut", "cut:", "x"), ("Copy", "copy:", "c"), ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")] {
        editItem.submenu!.addItem(withTitle: title, action: Selector((action)), keyEquivalent: key)
    }
    menu.addItem(appItem)
    menu.addItem(editItem)
    app.mainMenu = menu
    let window = SignInWindow { result in
        do {
            guard let result else { quit(130) }
            let account = try result.get()
            try put(account)
            try show(summary(account))
            quit(0)
        } catch { quit(1, error.localizedDescription) }
    }
    window.open()
    // Quit from the menu counts as cancelling.
    NotificationCenter.default.addObserver(forName: NSApplication.willTerminateNotification, object: nil, queue: nil) { _ in quit(130) }
    withExtendedLifetime(window) { app.run() }
}

func fail(_ error: Error) -> Never { quit(error is SessionRejected ? 3 : 1, error.localizedDescription) }

// The file has no top-level await. That would hold the main queue, which the sign-in window needs.
func runAsync(_ work: @escaping () async throws -> Void) -> Never {
    Task {
        do { try await work() } catch { fail(error) }
        quit(0)
    }
    dispatchMain()
}

let arguments = Array(CommandLine.arguments.dropFirst())
let id = arguments.count == 2 ? Int64(arguments[1]).flatMap { $0 > 0 ? $0 : nil } : nil
do {
    switch (arguments.first, arguments.count, id) {
    case ("list", 1, _):
        try show(try store.update().sorted { $0.name.lowercased() < $1.name.lowercased() }.map(summary))
    case ("add", 1, _):
        MainActor.assumeIsolated { addWithWindow() }
    case ("session", 2, let id?):
        if isatty(STDOUT_FILENO) != 0 { quit(1, "This prints a secret. The EasyAFK launcher reads it through a pipe.") }
        runAsync { print(try await session(id)) }
    case ("remove", 2, let id?):
        try store.update { $0.filter { $0.id != id } }
    #if TESTING
    case ("put", 1, _):
        guard let value = Roblox.clean(readLine() ?? "") else { throw Failure("That is not a session value.") }
        runAsync {
            let account = try await Roblox.identify(value)
            try put(account)
            try show(summary(account))
        }
    #endif
    default:
        quit(1, "Use EasyAFK to manage saved accounts.")
    }
    quit(0)
} catch { fail(error) }
