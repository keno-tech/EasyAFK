import Foundation

struct SessionRejected: LocalizedError {
    let errorDescription: String? = "Roblox did not accept this session. Sign in to the account again."
}

enum Roblox {
    static let cookieName = ".ROBLOSECURITY"

    #if TESTING
    static let lookup = URL(string: ProcessInfo.processInfo.environment["TEST_ROBLOX"]! + "/v1/users/authenticated")!
    static let signIn = URL(string: ProcessInfo.processInfo.environment["TEST_ROBLOX"]! + "/login")!
    static let games = URL(string: ProcessInfo.processInfo.environment["TEST_ROBLOX"]! + "/games")!
    static let domain = "127.0.0.1"
    private static let scheme = "http", secure = ""
    #else
    static let lookup = URL(string: "https://users.roblox.com/v1/users/authenticated")!
    static let signIn = URL(string: "https://www.roblox.com/login")!
    static let games = URL(string: "https://www.roblox.com/games")!
    static let domain = "roblox.com"
    private static let scheme = "https", secure = "; Domain=.roblox.com; Secure"
    #endif

    static func owns(_ host: String) -> Bool {
        let host = host.hasPrefix(".") ? String(host.dropFirst()) : host
        return host == domain || host.hasSuffix("." + domain)
    }

    static func isPage(_ url: URL) -> Bool { url.scheme == scheme && owns(url.host ?? "") }

    static func game(_ place: Int64) -> URL { games.appendingPathComponent(String(place)) }

    /// The session as Roblox itself would set it, out of reach of scripts on the page.
    static func cookies(for session: String) -> [HTTPCookie] {
        HTTPCookie.cookies(withResponseHeaderFields: ["Set-Cookie": "\(cookieName)=\(session); Path=/; HttpOnly" + secure], for: games)
    }

    /// The bare session value from pasted text, or nil if it cannot be one.
    static func clean(_ text: String) -> String? {
        var text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.lowercased().hasPrefix(cookieName.lowercased() + "=") { text = String(text.dropFirst(cookieName.count + 1)) }
        while text.hasSuffix(";") { text.removeLast() }
        // The same characters launch.py accepts.
        let allowed = text.utf8.allSatisfy { (0x21...0x7e).contains($0) && $0 != UInt8(ascii: ";") && $0 != UInt8(ascii: ",") }
        return !text.isEmpty && text.utf8.count < 16384 && allowed ? text : nil
    }

    private final class NoRedirects: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest) async -> URLRequest? { nil }
    }

    private struct User: Decodable { let id: Int64; let name: String }

    /// Ask Roblox whose session this is.
    static func identify(_ session: String) async throws -> Account {
        let settings = URLSessionConfiguration.ephemeral
        settings.httpCookieStorage = nil
        settings.httpShouldSetCookies = false
        settings.timeoutIntervalForRequest = 20
        settings.timeoutIntervalForResource = 30
        let client = URLSession(configuration: settings)
        defer { client.finishTasksAndInvalidate() }
        var request = URLRequest(url: lookup)
        request.setValue(cookieName + "=" + session, forHTTPHeaderField: "Cookie")
        let data: Data, response: URLResponse
        do { (data, response) = try await client.data(for: request, delegate: NoRedirects()) } catch is URLError {
            throw Failure("Could not reach Roblox. Check your connection and try again.")
        }
        guard let http = response as? HTTPURLResponse else { throw Failure("Roblox sent an unexpected answer.") }
        if http.statusCode == 401 { throw SessionRejected() }
        guard http.statusCode == 200, let user = try? JSONDecoder().decode(User.self, from: data), user.id > 0 else {
            throw Failure("Roblox could not check the account (HTTP \(http.statusCode)). Try again later.")
        }
        return Account(id: user.id, name: user.name, session: replacement(http) ?? session, lastUsed: Date(), expired: false)
    }

    // Roblox can replace a session in any response. The old value may then stop working.
    private static func replacement(_ response: HTTPURLResponse) -> String? {
        let headers = response.allHeaderFields.reduce(into: [String: String]()) { result, field in
            if let name = field.key as? String, let value = field.value as? String { result[name] = value }
        }
        return HTTPCookie.cookies(withResponseHeaderFields: headers, for: lookup)
            .first { $0.name == cookieName }.flatMap { clean($0.value) }
    }
}
