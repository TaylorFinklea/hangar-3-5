import AppKit
import Network
import OSLog
import Security

func validBundle() -> Bool {
    var current: SecCode?
    var signed: SecStaticCode?
    guard SecCodeCopySelf([], &current) == errSecSuccess, let current,
          SecCodeCopyStaticCode(current, [], &signed) == errSecSuccess, let signed
    else { return false }
    return SecStaticCodeCheckValidity(signed, SecCSFlags(rawValue: kSecCSStrictValidate), nil)
        == errSecSuccess
}

let logger = Logger(subsystem: "local.hangar-3-5.export.app", category: "exporter")

guard validBundle() else {
    logger.error("Bundle validation failed")
    exit(78)
}

let bundle = Bundle.main
guard let host = bundle.infoDictionary?["GatewayHost"] as? String,
      let python = bundle.infoDictionary?["PythonRuntime"] as? String,
      let runner = bundle.url(forResource: "runner", withExtension: "py") else {
    logger.error("Exporter configuration unavailable")
    exit(78)
}

func runChild(_ mode: String) -> Int32 {
    guard validBundle() else {
        logger.error("Bundle validation failed")
        return 78
    }
    let child = Process()
    child.executableURL = URL(fileURLWithPath: python)
    child.arguments = ["-I", "-S", "-B", runner.path, mode]
    child.environment = ["HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin"]
    child.currentDirectoryURL = URL(fileURLWithPath: "/")
    child.standardInput = FileHandle.nullDevice
    child.standardOutput = FileHandle.nullDevice
    child.standardError = FileHandle.nullDevice
    do {
        try child.run()
    } catch {
        logger.error("Failed to launch exporter")
        return 70
    }
    let queue = DispatchQueue(label: "export.watchdog")
    signal(SIGTERM, SIG_IGN)
    let stop = DispatchSource.makeSignalSource(signal: SIGTERM, queue: queue)
    stop.setEventHandler { if child.isRunning { child.terminate() } }
    stop.resume()
    defer { stop.cancel() }
    queue.asyncAfter(deadline: .now() + 32) {
        if child.isRunning { child.terminate() }
    }
    queue.asyncAfter(deadline: .now() + 35) {
        if child.isRunning { kill(child.processIdentifier, SIGKILL) }
    }
    child.waitUntilExit()
    let status = child.terminationReason == .exit ? child.terminationStatus : 1
    if status != 0 {
        logger.error("Exporter process failed")
    }
    return status
}

switch Array(CommandLine.arguments.dropFirst()) {
case ["--export"]: exit(runChild("--export"))
case ["--probe"]: exit(runChild("--probe"))
case []: break
default: exit(64)
}

// Only a user opening the app initiates the foreground permission request.
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 440, height: 124),
                      styleMask: [.titled, .closable], backing: .buffered, defer: false)
window.title = "Hangar 3-5 Export"
let label = NSTextField(wrappingLabelWithString:
    "Allow Local Network access to check the connection to your gateway. This check sends no disk readings.")
label.frame = NSRect(x: 24, y: 20, width: 392, height: 78)
label.font = .systemFont(ofSize: 15)
window.contentView?.addSubview(label)
window.center()
window.makeKeyAndOrderFront(nil)
app.activate(ignoringOtherApps: true)
let observer = NotificationCenter.default.addObserver(
    forName: NSWindow.willCloseNotification, object: window, queue: .main
) { _ in exit(1) }
let connection = NWConnection(host: NWEndpoint.Host(host), port: 443, using: .tls)
connection.stateUpdateHandler = { state in
    switch state {
    case .waiting:
        label.stringValue = "Waiting for gateway access. Check Local Network permission and Wi-Fi."
    case .failed:
        logger.error("Gateway connection failed")
        label.stringValue = "Gateway unavailable. Check Local Network access, Wi-Fi and TLS, then reopen."
        DispatchQueue.main.asyncAfter(deadline: .now() + 10) { exit(1) }
    case .ready:
        connection.cancel()
        DispatchQueue.global().async {
            let result = runChild("--probe")
            DispatchQueue.main.async {
                label.stringValue = result == 0 ? "Gateway connection verified." :
                    "The exporter couldn’t verify the gateway connection."
                DispatchQueue.main.asyncAfter(deadline: .now() + 3) { exit(result) }
            }
        }
    default: break
    }
}
connection.start(queue: .main)
DispatchQueue.main.asyncAfter(deadline: .now() + 120) { exit(1) }
app.run()
