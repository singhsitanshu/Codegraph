// The native shell of CodeGraph.app: it runs the bundled server for as long as the
// app is open and shows its dashboard. The server owns everything else, including
// the database and the embedding model.

import AppKit
import Darwin
import Security
import WebKit

// Fixed, because paired clients keep the MCP address in their settings.
let serverPort: UInt16 = 48737
let serverOrigin = "http://127.0.0.1:\(serverPort)"
let sessionHeader = "X-CodeGraph-Session"

struct ShellError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

// MARK: - Server

/// Runs the bundled server. Once it says on its output that it holds the port, it is
/// sent the session token as the first line of its input. It shuts down when that input
/// closes, so it also stops if this app crashes.
@MainActor
final class Server {
    private static let startupLimit: Duration = .seconds(240)
    // Generous, because macOS checks a new copy of the app when it first runs.
    private static let portLimit: Duration = .seconds(60)
    // The same line as PORT_HELD in desktop_runtime.py.
    private static let portHeld = Data("port-held\n".utf8)
    // The database needs time to close its files. Force is the last resort.
    private static let closeLimit: Duration = .seconds(60)
    private static let terminateLimit: Duration = .seconds(10)

    let logFile = FileManager.default
        .urls(for: .libraryDirectory, in: .userDomainMask)[0]
        .appending(path: "Logs/CodeGraph/server.log")

    /// Called when the server stops without having been asked to.
    var onUnexpectedExit: () -> Void = {}

    private var process: Process?
    private var input: FileHandle?

    static func executable() throws -> URL {
        let file = Bundle.main.bundleURL
            .appending(path: "Contents/Resources/backend/codegraph-backend")
        guard FileManager.default.isExecutableFile(atPath: file.path) else {
            throw ShellError(message: "This copy of CodeGraph is incomplete. Install it again.")
        }
        return file
    }

    /// Starts the server and returns its session token once it is ready.
    func start() async throws -> String {
        let executable = try Self.executable()
        // Only for a clear message: another program could still take the port after this.
        guard !Self.isPortInUse() else {
            throw ShellError(
                message: "Another program is using port \(serverPort), which CodeGraph needs. "
                    + "If CodeGraph was just closed, wait a moment and try again.")
        }

        let token = try Self.makeToken()
        let data = try Self.dataDirectory()
        let log = try openLog()
        let pipe = Pipe()
        let input = pipe.fileHandleForWriting
        // Writing to a server that already stopped must fail, not end this app.
        _ = fcntl(input.fileDescriptor, F_SETNOSIGPIPE, 1)
        let output = Pipe()
        defer { try? output.fileHandleForReading.close() }

        let process = Process()
        process.executableURL = executable
        process.arguments = [
            "serve",
            "--resources", Bundle.main.bundleURL.appending(path: "Contents/Resources").path,
            "--data", data.path,
            "--port", String(serverPort),
        ]
        process.environment = Self.environment()
        process.currentDirectoryURL = data
        process.standardInput = pipe
        process.standardOutput = output
        process.standardError = log
        process.terminationHandler = { ended in
            let identifier = ended.processIdentifier
            Task { @MainActor [weak self] in self?.didExit(identifier) }
        }
        isReady = false
        try process.run()
        // Otherwise the output would not end when the server does.
        try? output.fileHandleForWriting.close()
        self.process = process
        self.input = input

        do {
            try await Self.waitUntilPortIsHeld(process, output.fileHandleForReading)
            try input.write(contentsOf: Data("\(token)\n".utf8))
            try await waitUntilReady(process, token: token)
        } catch {
            await stop()
            throw error is CancellationError ? error : ShellError(message: Self.startFailure(error))
        }
        return token
    }

    /// Asks the server to shut down, and forces it only if it does not.
    func stop() async {
        guard let process else { return }
        // Cleared first: an exit from here on is expected.
        self.process = nil
        try? input?.close()
        input = nil
        if await Self.waitForExit(process, Self.closeLimit) { return }
        process.terminate()
        if await Self.waitForExit(process, Self.terminateLimit) { return }
        kill(process.processIdentifier, SIGKILL)
        _ = await Self.waitForExit(process, .seconds(2))
    }

    private func didExit(_ identifier: Int32) {
        // While starting, waitUntilReady notices the exit and reports it.
        guard let process, process.processIdentifier == identifier, isReady else { return }
        self.process = nil
        try? input?.close()
        input = nil
        onUnexpectedExit()
    }

    private var isReady = false

    /// Waits for the server's own word that it holds the port. An answer on the port
    /// proves nothing, since any program could give it. Reading never blocks.
    private static func waitUntilPortIsHeld(
        _ process: Process, _ output: FileHandle
    ) async throws {
        let descriptor = output.fileDescriptor
        guard fcntl(descriptor, F_SETFL, O_NONBLOCK) == 0 else {
            throw ShellError(message: "CodeGraph's local server could not be reached.")
        }
        var received = Data()
        var buffer = [UInt8](repeating: 0, count: portHeld.count)
        let deadline = ContinuousClock.now + portLimit
        while ContinuousClock.now < deadline {
            try Task.checkCancellation()
            let count = read(descriptor, &buffer, buffer.count)
            let failure = errno
            if count > 0 {
                received.append(contentsOf: buffer[..<count])
                guard portHeld.starts(with: received) else {
                    throw ShellError(message: "CodeGraph's local server gave an unexpected answer.")
                }
                if received == portHeld { return }
                continue
            }
            guard count < 0, failure == EAGAIN || failure == EINTR, process.isRunning else {
                throw ShellError(message: "CodeGraph's local server stopped while starting.")
            }
            try await Task.sleep(for: .milliseconds(50))
        }
        throw ShellError(message: "CodeGraph's local server took too long to start.")
    }

    private func waitUntilReady(_ process: Process, token: String) async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.connectionProxyDictionary = [:]
        configuration.timeoutIntervalForRequest = 5
        let session = URLSession(
            configuration: configuration, delegate: RefuseRedirects(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }

        var request = URLRequest(url: URL(string: "\(serverOrigin)/health")!)
        request.setValue(token, forHTTPHeaderField: sessionHeader)
        request.cachePolicy = .reloadIgnoringLocalCacheData

        let deadline = ContinuousClock.now + Self.startupLimit
        while ContinuousClock.now < deadline {
            try Task.checkCancellation()
            guard process.isRunning else {
                throw ShellError(message: "CodeGraph's local server stopped while starting.")
            }
            if let (_, response) = try? await session.data(for: request),
                (response as? HTTPURLResponse)?.statusCode == 200, process.isRunning
            {
                isReady = true
                return
            }
            try await Task.sleep(for: .milliseconds(400))
        }
        throw ShellError(message: "CodeGraph's local server took too long to start.")
    }

    private static func startFailure(_ error: Error) -> String {
        let reason =
            (error as? ShellError)?.message ?? "CodeGraph's local server could not be started."
        return "\(reason) The logs have the details."
    }

    private static func waitForExit(_ process: Process, _ limit: Duration) async -> Bool {
        let deadline = ContinuousClock.now + limit
        while process.isRunning {
            if ContinuousClock.now >= deadline { return false }
            // Not cancellable: quitting early would leave the server behind.
            await Task.detached { try? await Task.sleep(for: .milliseconds(100)) }.value
        }
        return true
    }

    private static func isPortInUse() -> Bool {
        let descriptor = socket(AF_INET, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return false }
        defer { close(descriptor) }
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = serverPort.bigEndian
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        return withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(descriptor, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) == 0
            }
        }
    }

    private static func makeToken() throws -> String {
        var bytes = [UInt8](repeating: 0, count: 32)
        guard SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) == errSecSuccess else {
            throw ShellError(message: "macOS could not create a secure session.")
        }
        return bytes.map { String(format: "%02x", $0) }.joined()
    }

    private static func dataDirectory() throws -> URL {
        let directory = FileManager.default
            .urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appending(path: "CodeGraph/v1")
        try createPrivateDirectory(directory)
        return directory
    }

    private static func createPrivateDirectory(_ directory: URL) throws {
        try FileManager.default.createDirectory(
            at: directory, withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700])
    }

    /// Only what the server needs, so no API key set for the whole login reaches it.
    private static func environment() -> [String: String] {
        let kept = ["HOME", "USER", "LOGNAME", "TMPDIR", "LANG"]
        var environment = ProcessInfo.processInfo.environment.filter { kept.contains($0.key) }
        environment["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        // Empty, so no .env file is read.
        environment["SETTINGS_ENV_FILE"] = ""
        environment["CODEGRAPH_DESKTOP"] = "1"
        environment["CORS_ORIGINS"] = "[\"\(serverOrigin)\"]"
        return environment
    }

    /// Opens a new log and keeps the one from the previous start.
    private func openLog() throws -> FileHandle {
        let files = FileManager.default
        try Self.createPrivateDirectory(logFile.deletingLastPathComponent())
        let previous = logFile.deletingLastPathComponent().appending(path: "server.previous.log")
        if files.fileExists(atPath: logFile.path) {
            try? files.removeItem(at: previous)
            try? files.moveItem(at: logFile, to: previous)
        }
        guard
            files.createFile(
                atPath: logFile.path, contents: nil, attributes: [.posixPermissions: 0o600])
        else { throw ShellError(message: "CodeGraph could not create its log file.") }
        return try FileHandle(forWritingTo: logFile)
    }
}

/// Keeps the session token from following a redirect.
final class RefuseRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

// MARK: - Agents

/// A coding client that answers questions in the user's own Terminal and account.
enum Agent: String, CaseIterable {
    case codex
    case claude

    var label: String {
        switch self {
        case .codex: "Codex"
        case .claude: "Claude Code"
        }
    }

    var provider: String {
        switch self {
        case .codex: "OpenAI"
        case .claude: "Anthropic"
        }
    }

    /// The Terminal script that pairs the client and waits for questions. Terminal
    /// runs it from a login shell, so it finds clients on the user's own PATH.
    func script(helper: String) -> String {
        """
        #!/bin/sh
        rm -f -- "$0"
        export SETTINGS_ENV_FILE=''
        helper=\(shellQuoted(helper))
        echo 'Pairing \(label) with CodeGraph...'
        if ! "$helper" pairing pair \(rawValue) --port \(serverPort) >/dev/null; then
            echo
            echo '\(label) was not connected.'
            echo 'If it is set up for another CodeGraph server, remove that pairing with the'
            echo 'command below, then choose \(label) in the Agents menu again.'
            printf '\\n  %s pairing revoke \(rawValue)\\n\\n' \(shellQuoted(shellQuoted(helper)))
            exit 1
        fi
        exec "$helper" pairing connect \(rawValue) --port \(serverPort)

        """
    }

    @MainActor
    func openInTerminal() async throws {
        let helper = try Server.executable().path
        guard
            let terminal = NSWorkspace.shared.urlForApplication(
                withBundleIdentifier: "com.apple.Terminal")
        else { throw ShellError(message: "Terminal could not be found on this Mac.") }

        // Opening a file needs no permission to control Terminal. The script holds no
        // secret and removes itself.
        let file = FileManager.default.temporaryDirectory
            .appending(path: "CodeGraph-\(rawValue)-\(UUID().uuidString).command")
        guard
            FileManager.default.createFile(
                atPath: file.path, contents: Data(script(helper: helper).utf8),
                attributes: [.posixPermissions: 0o700])
        else { throw ShellError(message: "The Terminal script could not be created.") }
        do {
            _ = try await NSWorkspace.shared.open(
                [file], withApplicationAt: terminal, configuration: .init())
        } catch {
            try? FileManager.default.removeItem(at: file)
            throw error
        }
    }
}

func shellQuoted(_ text: String) -> String {
    "'" + text.replacingOccurrences(of: "'", with: "'\\''") + "'"
}

// MARK: - Dashboard

func isDashboard(_ url: URL) -> Bool {
    url.scheme == "http" && url.host() == "127.0.0.1" && url.port == Int(serverPort)
        && url.user() == nil && url.password() == nil && url.path() == "/"
}

func isExternalLink(_ url: URL) -> Bool {
    guard let scheme = url.scheme?.lowercased(), let host = url.host()?.lowercased() else {
        return false
    }
    // The dashboard works only in this window, where its requests carry the session.
    return ["http", "https"].contains(scheme)
        && !(["127.0.0.1", "localhost"].contains(host) && url.port == Int(serverPort))
}

/// Marks the page as the desktop app and adds the session to its own requests only.
func dashboardScript(token: String) -> String {
    """
    (() => {
      const origin = "\(serverOrigin)";
      if (window.location.origin !== origin) return;
      const session = "\(token)";
      const nativeFetch = window.fetch.bind(window);
      window.__CODEGRAPH_DESKTOP__ = true;
      window.fetch = async (input, init) => {
        const request = new Request(input, init);
        if (new URL(request.url).origin !== origin) return nativeFetch(request);
        const headers = new Headers(request.headers);
        headers.set("\(sessionHeader)", session);
        // A redirect could carry the header to another site.
        return nativeFetch(new Request(request, { headers, redirect: "error" }));
      };
    })();
    """
}

/// Shows the dashboard, and nothing but the dashboard.
@MainActor
final class Dashboard: NSObject, WKNavigationDelegate, WKUIDelegate {
    let view: WKWebView
    var onFailure: (String) -> Void = { _ in }
    private let token: String

    init(token: String) {
        self.token = token
        let configuration = WKWebViewConfiguration()
        // The page keeps nothing between runs, so nothing is written to disk.
        configuration.websiteDataStore = .nonPersistent()
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        configuration.userContentController.addUserScript(
            WKUserScript(
                source: dashboardScript(token: token), injectionTime: .atDocumentStart,
                forMainFrameOnly: true))
        view = WKWebView(frame: .zero, configuration: configuration)
        super.init()
        view.navigationDelegate = self
        view.uiDelegate = self
        view.allowsMagnification = false
        view.allowsBackForwardNavigationGestures = false
        view.setAccessibilityLabel("CodeGraph dashboard")
    }

    /// The script below covers only the page's own requests. This one carries the
    /// session itself, and the server answers with a cookie that opens the static files.
    func load() {
        var request = URLRequest(url: URL(string: "\(serverOrigin)/")!)
        request.setValue(token, forHTTPHeaderField: sessionHeader)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        view.load(request)
    }

    func webView(
        _ webView: WKWebView, decidePolicyFor action: WKNavigationAction
    ) async -> WKNavigationActionPolicy {
        guard let url = action.request.url else { return .cancel }
        if action.targetFrame?.isMainFrame == true, isDashboard(url), !action.shouldPerformDownload {
            return .allow
        }
        // Links that open a new window arrive in createWebViewWith.
        if action.targetFrame != nil { openIfClicked(action) }
        return action.targetFrame == nil && isExternalLink(url) ? .allow : .cancel
    }

    func webView(
        _ webView: WKWebView, decidePolicyFor response: WKNavigationResponse
    ) async -> WKNavigationResponsePolicy {
        response.canShowMIMEType ? .allow : .cancel
    }

    func webView(
        _ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
        for action: WKNavigationAction, windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        openIfClicked(action)
        return nil
    }

    /// Only a click opens the browser: answers can contain links nobody chose.
    private func openIfClicked(_ action: WKNavigationAction) {
        guard action.navigationType == .linkActivated, let url = action.request.url,
            isExternalLink(url)
        else { return }
        NSWorkspace.shared.open(url)
    }

    func webView(
        _ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: Error
    ) {
        // A navigation this class refused, or one that a newer one replaced.
        let failure = error as NSError
        if failure.domain == NSURLErrorDomain, failure.code == NSURLErrorCancelled { return }
        if failure.domain == "WebKitErrorDomain", failure.code == 102 { return }
        onFailure("The dashboard could not be loaded.")
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        load()
    }

    func webView(
        _ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo
    ) async {
        _ = await ask(message, buttons: ["OK"])
    }

    func webView(
        _ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo
    ) async -> Bool {
        await ask(message, buttons: ["OK", "Cancel"])
    }

    private func ask(_ message: String, buttons: [String]) async -> Bool {
        guard let window = view.window else { return false }
        let alert = NSAlert()
        alert.messageText = "CodeGraph"
        alert.informativeText = message
        buttons.forEach { alert.addButton(withTitle: $0) }
        return await alert.beginSheetModal(for: window) == .alertFirstButtonReturn
    }
}

// MARK: - Status screen

/// Shown whenever the dashboard is not: while starting, stopping and after a failure.
@MainActor
final class StatusView: NSView {
    private let heading = NSTextField(labelWithString: "")
    private let detail = NSTextField(wrappingLabelWithString: "")
    private let spinner = NSProgressIndicator()
    private let buttons = NSStackView()

    init(target: AnyObject, retry: Selector, showLogs: Selector) {
        super.init(frame: .zero)
        let icon = NSImageView(image: NSApp.applicationIconImage)
        icon.imageScaling = .scaleProportionallyUpOrDown
        icon.setAccessibilityElement(false)
        heading.font = .systemFont(ofSize: 22, weight: .semibold)
        detail.font = .systemFont(ofSize: 13)
        detail.textColor = .secondaryLabelColor
        detail.alignment = .center
        spinner.style = .spinning
        spinner.controlSize = .small

        let retryButton = NSButton(title: "Try Again", target: target, action: retry)
        retryButton.keyEquivalent = "\r"
        let logsButton = NSButton(title: "Show Logs", target: target, action: showLogs)
        buttons.setViews([logsButton, retryButton], in: .center)

        let stack = NSStackView(views: [icon, heading, detail, spinner, buttons])
        stack.orientation = .vertical
        stack.spacing = 12
        stack.setCustomSpacing(18, after: icon)
        stack.setCustomSpacing(20, after: detail)
        stack.translatesAutoresizingMaskIntoConstraints = false
        addSubview(stack)
        NSLayoutConstraint.activate([
            icon.widthAnchor.constraint(equalToConstant: 112),
            icon.heightAnchor.constraint(equalToConstant: 112),
            detail.widthAnchor.constraint(equalToConstant: 420),
            stack.centerXAnchor.constraint(equalTo: centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: centerYAnchor, constant: -20),
        ])
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError("Not used") }

    func showProgress(_ title: String, _ message: String) {
        show(title, message, isFailure: false)
    }

    func showFailure(_ title: String, _ message: String) {
        show(title, message, isFailure: true)
    }

    private func show(_ title: String, _ message: String, isFailure: Bool) {
        heading.stringValue = title
        detail.stringValue = message
        buttons.isHidden = !isFailure
        spinner.isHidden = isFailure
        if isFailure { spinner.stopAnimation(nil) } else { spinner.startAnimation(nil) }
        NSAccessibility.post(
            element: NSApp as Any, notification: .announcementRequested,
            userInfo: [
                .announcement: "\(title). \(message)",
                .priority: NSAccessibilityPriorityLevel.high.rawValue,
            ])
    }
}

// MARK: - Application

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private let server = Server()
    private var window: NSWindow!
    private var statusView: StatusView!
    private var dashboard: Dashboard?
    private var startTask: Task<Void, Never>?
    private var isQuitting = false
    private var activity: NSObjectProtocol?

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Without this macOS slows the app down while Terminal covers its window, just
        // when the dashboard is waiting for an answer.
        activity = ProcessInfo.processInfo.beginActivity(
            options: .userInitiatedAllowingIdleSystemSleep, reason: "Running the local server")
        NSApp.mainMenu = makeMenu()
        makeWindow()
        server.onUnexpectedExit = { [weak self] in
            self?.showFailure("CodeGraph stopped", "Its local server stopped unexpectedly.")
        }
        start()
        NSApp.activate()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard !isQuitting else { return .terminateLater }
        isQuitting = true
        let starting = startTask
        starting?.cancel()
        closeDashboard()
        statusView.showProgress("Closing CodeGraph", "Saving the local database.")
        Task {
            // A start that was interrupted stops its own server.
            await starting?.value
            await server.stop()
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }

    // MARK: Server and dashboard

    @objc private func start() {
        guard startTask == nil, !isQuitting else { return }
        closeDashboard()
        statusView.showProgress(
            "Starting CodeGraph",
            "Opening the local database and search model. The first start can take a minute.")
        startTask = Task {
            defer { startTask = nil }
            do {
                // Still running if only the dashboard failed to load.
                await server.stop()
                let token = try await server.start()
                try Task.checkCancellation()
                showDashboard(token: token)
            } catch is CancellationError {
            } catch {
                showFailure("CodeGraph could not start", error.localizedDescription)
            }
        }
    }

    private func showDashboard(token: String) {
        let dashboard = Dashboard(token: token)
        dashboard.onFailure = { [weak self] message in
            self?.showFailure("CodeGraph could not open", message)
        }
        self.dashboard = dashboard
        window.contentView = dashboard.view
        window.makeFirstResponder(dashboard.view)
        window.toolbar?.validateVisibleItems()
        dashboard.load()
    }

    private func showFailure(_ title: String, _ message: String) {
        guard !isQuitting else { return }
        closeDashboard()
        statusView.showFailure(title, message)
    }

    private func closeDashboard() {
        window.attachedSheet.map { window.endSheet($0) }
        dashboard = nil
        window.contentView = statusView
        window.toolbar?.validateVisibleItems()
    }

    @objc private func reloadDashboard() {
        dashboard?.load()
    }

    @objc private func showLogs() {
        NSWorkspace.shared.activateFileViewerSelecting([server.logFile])
    }

    // MARK: Agents

    @objc private func connectCodex() { connect(.codex) }
    @objc private func connectClaude() { connect(.claude) }

    private func connect(_ agent: Agent) {
        guard dashboard != nil, window.attachedSheet == nil else { return }
        let alert = NSAlert()
        alert.messageText = "Connect \(agent.label)?"
        alert.informativeText = """
            This opens Terminal, adds CodeGraph to \(agent.label)'s MCP servers and replaces \
            any earlier pairing. Enter the setup code it prints in the dashboard, and keep \
            that Terminal window open.

            \(agent.label) then opens there for each question you ask. It sends the code it \
            reads to \(agent.provider) under your own account and counts toward your plan \
            or billing.
            """
        alert.addButton(withTitle: "Open Terminal")
        alert.addButton(withTitle: "Cancel")
        Task {
            guard await alert.beginSheetModal(for: window) == .alertFirstButtonReturn,
                dashboard != nil
            else { return }
            do {
                try await agent.openInTerminal()
            } catch {
                let failure = NSAlert()
                failure.alertStyle = .warning
                failure.messageText = "\(agent.label) could not be opened"
                failure.informativeText = error.localizedDescription
                await failure.beginSheetModal(for: window)
            }
        }
    }

    private func action(for agent: Agent) -> Selector {
        switch agent {
        case .codex: #selector(connectCodex)
        case .claude: #selector(connectClaude)
        }
    }

    // MARK: Window and menus

    private func makeWindow() {
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1360, height: 860),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.title = "CodeGraph"
        window.contentMinSize = NSSize(width: 860, height: 560)
        window.tabbingMode = .disallowed
        // The dashboard has only a light design.
        window.appearance = NSAppearance(named: .aqua)
        window.backgroundColor = NSColor(srgbRed: 0.961, green: 0.965, blue: 0.945, alpha: 1)
        statusView = StatusView(
            target: self, retry: #selector(start), showLogs: #selector(showLogs))
        window.contentView = statusView

        let toolbar = NSToolbar(identifier: "Main")
        toolbar.delegate = self
        toolbar.displayMode = .iconAndLabel
        toolbar.allowsUserCustomization = false
        window.toolbar = toolbar
        window.toolbarStyle = .unified
        window.center()
        window.makeKeyAndOrderFront(nil)
    }

    private func makeMenu() -> NSMenu {
        let menu = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) -> NSMenu {
            let submenu = NSMenu(title: title)
            submenu.items = items
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.submenu = submenu
            menu.addItem(item)
            return submenu
        }
        // Without a target, an item goes to whatever has the focus.
        func item(
            _ title: String, _ action: Selector, _ key: String = "",
            _ modifiers: NSEvent.ModifierFlags = .command, target: AnyObject? = nil
        ) -> NSMenuItem {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
            item.keyEquivalentModifierMask = modifiers
            item.target = target
            return item
        }

        _ = add(
            "CodeGraph",
            [
                item("About CodeGraph", #selector(NSApplication.orderFrontStandardAboutPanel(_:))),
                .separator(),
                item("Hide CodeGraph", #selector(NSApplication.hide(_:)), "h"),
                item(
                    "Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h",
                    [.command, .option]),
                item("Show All", #selector(NSApplication.unhideAllApplications(_:))),
                .separator(),
                item("Quit CodeGraph", #selector(NSApplication.terminate(_:)), "q"),
            ])
        _ = add(
            "Edit",
            [
                item("Undo", Selector(("undo:")), "z"),
                item("Redo", Selector(("redo:")), "z", [.command, .shift]),
                .separator(),
                item("Cut", #selector(NSText.cut(_:)), "x"),
                item("Copy", #selector(NSText.copy(_:)), "c"),
                item("Paste", #selector(NSText.paste(_:)), "v"),
                item("Select All", #selector(NSText.selectAll(_:)), "a"),
            ])
        _ = add(
            "View",
            [
                item("Reload Dashboard", #selector(reloadDashboard), "r", target: self),
                .separator(),
                item(
                    "Enter Full Screen", #selector(NSWindow.toggleFullScreen(_:)), "f",
                    [.command, .control]),
            ])
        _ = add(
            "Agents",
            Agent.allCases.map { item("Connect \($0.label)…", action(for: $0), target: self) })
        NSApp.windowsMenu = add(
            "Window",
            [
                item("Close", #selector(NSWindow.performClose(_:)), "w"),
                item("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
                item("Zoom", #selector(NSWindow.performZoom(_:))),
            ])
        NSApp.helpMenu = add("Help", [item("Show Logs", #selector(showLogs), target: self)])
        return menu
    }

    private func isEnabled(_ action: Selector?) -> Bool {
        switch action {
        case #selector(connectCodex), #selector(connectClaude), #selector(reloadDashboard):
            dashboard != nil && window.attachedSheet == nil
        default: true
        }
    }
}

extension AppDelegate: NSMenuItemValidation, NSToolbarItemValidation {
    func validateMenuItem(_ item: NSMenuItem) -> Bool { isEnabled(item.action) }
    func validateToolbarItem(_ item: NSToolbarItem) -> Bool { isEnabled(item.action) }
}

extension AppDelegate: NSToolbarDelegate {
    func toolbarDefaultItemIdentifiers(_ toolbar: NSToolbar) -> [NSToolbarItem.Identifier] {
        [.flexibleSpace] + Agent.allCases.map { .init($0.rawValue) }
    }

    func toolbarAllowedItemIdentifiers(_ toolbar: NSToolbar) -> [NSToolbarItem.Identifier] {
        toolbarDefaultItemIdentifiers(toolbar)
    }

    func toolbar(
        _ toolbar: NSToolbar, itemForItemIdentifier identifier: NSToolbarItem.Identifier,
        willBeInsertedIntoToolbar flag: Bool
    ) -> NSToolbarItem? {
        guard let agent = Agent(rawValue: identifier.rawValue) else { return nil }
        let item = NSToolbarItem(itemIdentifier: identifier)
        item.label = agent.label
        item.toolTip = "Connect \(agent.label) in Terminal"
        item.image = NSImage(systemSymbolName: "terminal", accessibilityDescription: nil)
        item.isBordered = true
        item.target = self
        item.action = action(for: agent)
        return item
    }
}

@main
enum CodeGraphApp {
    @MainActor
    static func main() {
        let delegate = AppDelegate()
        let application = NSApplication.shared
        application.setActivationPolicy(.regular)
        application.delegate = delegate
        // The application does not keep its delegate alive.
        withExtendedLifetime(delegate) { application.run() }
    }
}
