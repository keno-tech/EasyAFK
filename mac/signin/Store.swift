import CryptoKit
import Foundation

struct Account: Codable {
    let id: Int64
    var name: String
    var session: String
    var lastUsed: Date
    /// Roblox rejected this session. It needs a new sign-in.
    var expired: Bool
}

struct Failure: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

/// Saved accounts, encrypted with a key in this user's login keychain.
///
/// Apple's `security` tool holds the key, so rebuilding EasyAFK does not make macOS ask for
/// access again. Like the Windows launcher, this does not protect against programs you run.
struct Store {
    let folder: URL
    let service: String

    private var file: URL { folder.appendingPathComponent("accounts.dat") }
    private static let purpose = Data("EasyAFK saved accounts v1".utf8)
    private static let missing: Int32 = 44

    /// Read the accounts, or change them if `change` returns a new list. One process at a time.
    @discardableResult
    func update(_ change: ([Account]) -> [Account]? = { _ in nil }) throws -> [Account] {
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        let lock = open(folder.appendingPathComponent("accounts.lock").path, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard lock >= 0, flock(lock, LOCK_EX) == 0 else { throw Failure("Could not open the saved accounts.") }
        defer { close(lock) }
        let current = try load()
        guard let next = change(current) else { return current }
        try save(next)
        return next
    }

    private func load() throws -> [Account] {
        guard FileManager.default.fileExists(atPath: file.path) else { return [] }
        let data = try Data(contentsOf: file)
        if let key = try readKey(), let box = try? AES.GCM.SealedBox(combined: data),
           let plain = try? AES.GCM.open(box, using: key, authenticating: Self.purpose),
           let accounts = try? JSONDecoder().decode([Account].self, from: plain) {
            return accounts
        }
        // Keep the file. Saving over it would destroy accounts that might be recoverable.
        let aside = file.path + ".unreadable-" + String(Int(Date().timeIntervalSince1970))
        try FileManager.default.moveItem(atPath: file.path, toPath: aside)
        throw Failure("The saved sign-ins could not be decrypted. Sign in to your accounts again. The old file is kept at \(aside)")
    }

    private func save(_ accounts: [Account]) throws {
        let plain = try JSONEncoder().encode(accounts)
        let sealed = try AES.GCM.seal(plain, using: try readKey() ?? makeKey(), authenticating: Self.purpose)
        let temporary = folder.appendingPathComponent("accounts.tmp")
        try? FileManager.default.removeItem(at: temporary)
        guard FileManager.default.createFile(atPath: temporary.path, contents: sealed.combined,
                                             attributes: [.posixPermissions: 0o600]),
              rename(temporary.path, file.path) == 0 else { throw Failure("Could not save the account.") }
    }

    private func readKey() throws -> SymmetricKey? {
        let result = try security(["find-generic-password", "-s", service, "-a", NSUserName(), "-w"])
        if result.status == Self.missing { return nil }
        let text = result.output.trimmingCharacters(in: .whitespacesAndNewlines)
        guard result.status == 0, let data = Data(base64Encoded: text), data.count == 32 else {
            throw Failure("Could not read the EasyAFK key from your keychain. Unlock the login keychain and try again.")
        }
        return SymmetricKey(data: data)
    }

    private func makeKey() throws -> SymmetricKey {
        let text = SymmetricKey(size: .bits256).withUnsafeBytes { Data($0).base64EncodedString() }
        // Through stdin, because other users can see command arguments.
        _ = try security(["-i"], input: "add-generic-password -s \"\(service)\" -a \"\(NSUserName())\" -w \(text)\n")
        guard let key = try readKey() else { throw Failure("Could not save the EasyAFK key in your keychain.") }
        return key
    }

    private func security(_ arguments: [String], input: String = "") throws -> (status: Int32, output: String) {
        let process = Process(), stdin = Pipe(), stdout = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/security")
        process.arguments = arguments
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = FileHandle.nullDevice
        try process.run()
        stdin.fileHandleForWriting.write(Data(input.utf8))
        try stdin.fileHandleForWriting.close()
        let output = stdout.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        return (process.terminationStatus, String(decoding: output, as: UTF8.self))
    }
}
