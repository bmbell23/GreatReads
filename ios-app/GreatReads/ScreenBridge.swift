import os
import UIKit
import WebKit

/// The screen half of the bridge the pages already use on Android. They look for
/// `window.Android` and check for each function, so only what works here is offered:
/// anything missing falls back to what a plain browser does.
enum ScreenBridge {
    private static let script = """
    (() => {
      const last = {};
      let atHide = {};
      const post = (name, value) => {
        last[name] = value;
        window.webkit.messageHandlers.screen.postMessage({ name, value });
      };
      window.Android = {
        keepScreenOn: on => post('keepScreenOn', !!on),
        setBrightness: level => post('setBrightness', Number(level)),
        setDarkPage: dark => post('setDarkPage', !!dark),
      };
      // Going back can bring a page back as it was, without running its scripts
      // again. Repeat what it had asked for before its own tidying-up on the way out.
      addEventListener('pagehide', () => { atHide = { ...last }; });
      addEventListener('pageshow', e => {
        if (e.persisted) for (const name in atHide) post(name, atHide[name]);
      });
    })();
    """

    static func install(in controller: WKUserContentController, handler: WKScriptMessageHandler) {
        controller.add(handler, name: "screen")
        controller.addUserScript(WKUserScript(source: script, injectionTime: .atDocumentStart, forMainFrameOnly: true))
    }
}

/// Keep-awake and brightness. iOS brightness belongs to the whole iPad, not to the
/// app, so the level from before is put back whenever the app isn't in front.
final class ScreenControl {
    private let log = Logger(subsystem: "com.bmbell23.greatreads", category: "screen")
    private var wanted: CGFloat?
    private var original: CGFloat?
    private var isActive = UIApplication.shared.applicationState == .active

    init() {
        let center = NotificationCenter.default
        center.addObserver(self, selector: #selector(becameActive),
                           name: UIApplication.didBecomeActiveNotification, object: nil)
        center.addObserver(self, selector: #selector(resignedActive),
                           name: UIApplication.willResignActiveNotification, object: nil)
    }

    func keepAwake(_ on: Bool) {
        UIApplication.shared.isIdleTimerDisabled = on
        log.notice("awake \(on, privacy: .public)")
    }

    /// 0 to 1, or negative to hand the brightness back to iOS.
    func setBrightness(_ level: Double) {
        guard level >= 0 else {
            wanted = nil
            restore()
            return
        }
        wanted = CGFloat(min(level, 1))
        if isActive { apply() }
    }

    func reset() {
        keepAwake(false)
        setBrightness(-1)
    }

    private func apply() {
        guard let wanted else { return }
        if original == nil { original = UIScreen.main.brightness }
        UIScreen.main.brightness = wanted
        log.notice("brightness applied \(Double(wanted), format: .fixed(precision: 2), privacy: .public)")
    }

    private func restore() {
        guard let level = original else { return }
        UIScreen.main.brightness = level
        original = nil
        log.notice("brightness restored")
    }

    @objc private func becameActive() {
        isActive = true
        apply()
    }

    @objc private func resignedActive() {
        isActive = false
        restore()
    }
}
