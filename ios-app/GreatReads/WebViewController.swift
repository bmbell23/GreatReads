import UIKit
import WebKit

/// The whole app: one full-screen web view on the GreatReads server, plus a
/// retry screen for when the server can't be reached.
final class WebViewController: UIViewController {
    /// Same address as HOME_URL in simple-app's MainActivity. The host also has
    /// to be listed in Info.plist, or iOS refuses the plain-http connection.
    private static let home = URL(string: "http://100.69.184.113:8090/greatreads/")!

    private lazy var webView: WKWebView = {
        let config = WKWebViewConfiguration()
        config.allowsInlineMediaPlayback = true
        config.mediaTypesRequiringUserActionForPlayback = []
        ScreenBridge.install(in: config.userContentController, handler: self)
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = self
        view.uiDelegate = self
        view.allowsBackForwardNavigationGestures = true
        return view
    }()

    private let offlineView = UIContentUnavailableView(configuration: .empty())
    private var failedURL: URL?
    private var watches: [NSKeyValueObservation] = []
    private let screen = ScreenControl()
    /// What the page says about its theme; nil until it has said.
    private var pageIsDark: Bool?

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
        for subview in [webView, offlineView] as [UIView] {
            subview.translatesAutoresizingMaskIntoConstraints = false
            view.addSubview(subview)
            let safe = view.safeAreaLayoutGuide
            NSLayoutConstraint.activate([
                subview.topAnchor.constraint(equalTo: safe.topAnchor),
                subview.bottomAnchor.constraint(equalTo: safe.bottomAnchor),
                subview.leadingAnchor.constraint(equalTo: safe.leadingAnchor),
                subview.trailingAnchor.constraint(equalTo: safe.trailingAnchor),
            ])
        }
        offlineView.isHidden = true

        // Carry the page's own colour behind the clock and home indicator.
        watches = [
            webView.observe(\.underPageBackgroundColor) { [weak self] _, _ in self?.matchPageColour() },
            webView.observe(\.url) { [weak self] _, _ in self?.updateBars() },
        ]
        load(Self.home)
    }

    // MARK: Loading

    private func load(_ url: URL) {
        webView.load(URLRequest(url: url, timeoutInterval: 10))
    }

    func retryIfOffline() {
        guard let url = failedURL else { return }
        load(url)
    }

    private func showOffline(for url: URL, reason: String) {
        failedURL = url
        var content = UIContentUnavailableConfiguration.empty()
        content.image = UIImage(systemName: "wifi.slash")
        content.text = "Can't reach GreatReads"
        content.secondaryText = reason
        content.button = .borderedProminent()
        content.button.title = "Try again"
        content.buttonProperties.primaryAction = UIAction { [weak self] _ in self?.retryIfOffline() }
        offlineView.configuration = content
        setOffline(true)
    }

    private func setOffline(_ offline: Bool) {
        offlineView.isHidden = !offline
        webView.isHidden = offline
        matchPageColour()
    }

    // MARK: Status bar

    private func matchPageColour() {
        view.backgroundColor = webView.isHidden ? .systemBackground : webView.underPageBackgroundColor
        updateBars()
    }

    private func updateBars() {
        setNeedsStatusBarAppearanceUpdate()
        setNeedsUpdateOfHomeIndicatorAutoHidden()
    }

    /// Inside a book, same rule as Android: the ebook reader or the audiobook player.
    private var isBookOpen: Bool {
        guard isViewLoaded, !webView.isHidden, let page = webView.url?.lastPathComponent else { return false }
        return page == "reader.html" || page == "player.html"
    }

    override var prefersStatusBarHidden: Bool { isBookOpen }
    override var preferredStatusBarUpdateAnimation: UIStatusBarAnimation { .fade }
    override var prefersHomeIndicatorAutoHidden: Bool { isBookOpen }

    override var preferredStatusBarStyle: UIStatusBarStyle {
        if let pageIsDark, isViewLoaded, !webView.isHidden { return pageIsDark ? .lightContent : .darkContent }
        guard isViewLoaded, !webView.isHidden, let colour = webView.underPageBackgroundColor else { return .default }
        var white: CGFloat = 1
        guard colour.resolvedColor(with: traitCollection).getWhite(&white, alpha: nil) else { return .default }
        return white < 0.5 ? .lightContent : .darkContent
    }

    private func isOurs(_ url: URL) -> Bool { url.host == Self.home.host }
}

// MARK: - Navigation

extension WebViewController: WKNavigationDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        // Saving files isn't built yet (#516). Don't let a download replace the page.
        if action.shouldPerformDownload {
            decisionHandler(.cancel)
            return
        }
        // A tapped link to another site opens in Safari, not inside the app.
        if action.navigationType == .linkActivated, let url = action.request.url,
           ["http", "https"].contains(url.scheme ?? ""), !isOurs(url) {
            UIApplication.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        // The proxy answers 502 while the app behind it restarts. Offer a retry, not a dead page.
        if response.isForMainFrame, let http = response.response as? HTTPURLResponse,
           http.statusCode >= 500, let url = http.url {
            decisionHandler(.cancel)
            showOffline(for: url, reason: "The server had a problem (error \(http.statusCode)). Try again in a minute.")
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        failedURL = nil
        // A new page starts clean and asks again for what it needs, so a page that
        // left without tidying up can't keep the screen awake or its brightness.
        screen.reset()
        pageIsDark = nil
        setOffline(false)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        let nsError = error as NSError
        // Only real connection failures. A cancelled load (one page replacing
        // another) is normal and must not cover a working page.
        guard nsError.domain == NSURLErrorDomain, nsError.code != NSURLErrorCancelled else { return }
        let url = nsError.userInfo[NSURLErrorFailingURLErrorKey] as? URL
        showOffline(for: url ?? Self.home,
                    reason: "Check that Tailscale is connected.\n\n\(error.localizedDescription)")
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        // iOS reclaims the page's memory in the background; without this it stays blank.
        load(webView.url ?? Self.home)
    }
}

// MARK: - Requests from the page

extension WebViewController: WKScriptMessageHandler {
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, message.frameInfo.securityOrigin.host == Self.home.host,
              let body = message.body as? [String: Any], let name = body["name"] as? String,
              let value = body["value"] as? NSNumber else { return }
        switch name {
        case "keepScreenOn": screen.keepAwake(value.boolValue)
        case "setBrightness": screen.setBrightness(value.doubleValue)
        case "setDarkPage":
            pageIsDark = value.boolValue
            updateBars()
        default: break
        }
    }
}

// MARK: - Dialogs and new windows (WKWebView silently drops these otherwise)

extension WebViewController: WKUIDelegate {
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url {
            if isOurs(url) { load(url) } else { UIApplication.shared.open(url) }
        }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler() })
        show(alert, otherwise: completionHandler)
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in completionHandler(false) })
        alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(true) })
        show(alert, otherwise: { completionHandler(false) })
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        let alert = UIAlertController(title: nil, message: prompt, preferredStyle: .alert)
        alert.addTextField { $0.text = defaultText }
        alert.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in completionHandler(nil) })
        alert.addAction(UIAlertAction(title: "OK", style: .default) { [weak alert] _ in
            completionHandler(alert?.textFields?.first?.text ?? "")
        })
        show(alert, otherwise: { completionHandler(nil) })
    }

    /// WebKit crashes the app if a dialog's handler is never called, so answer
    /// straight away when there's already something on screen.
    private func show(_ alert: UIAlertController, otherwise fallback: () -> Void) {
        guard presentedViewController == nil, view.window != nil else { return fallback() }
        present(alert, animated: true)
    }
}
