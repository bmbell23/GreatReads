package com.ereader.simple;

import android.app.Activity;
import android.content.res.Configuration;
import android.os.Bundle;
import android.webkit.WebView;
import android.webkit.WebSettings;
import android.webkit.WebViewClient;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebResourceError;
import android.webkit.DownloadListener;
import android.webkit.URLUtil;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.content.Intent;
import android.net.Uri;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import java.io.InputStream;
import java.io.IOException;
import android.app.DownloadManager;
import android.os.Environment;
import android.view.ActionMode;
import android.view.Menu;
import android.view.MenuItem;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.graphics.Color;
import android.content.pm.PackageManager;
import java.lang.ref.WeakReference;

public class MainActivity extends Activity {
    private WebView webView;

    // #210: ONE WebView for the app's lifetime. Folding to the cover screen
    // destroys + recreates the Activity even with configChanges declared (a
    // physical display switch), and a recreated activity used to build a NEW
    // WebView and cold-load "/" — a loading screen, a reloaded page (killed
    // reading-session timers), and a ghost audio player (#207's symptom via a
    // second path). Instead the WebView is created once, on a
    // MutableContextWrapper, and every subsequent activity just re-points the
    // wrapper at itself and re-attaches the view: the live page (timer, audio,
    // scroll) carries over untouched. Everything the retained WebView's
    // clients/bridge need from an Activity is routed through sRef (the CURRENT
    // activity) or the application context — never a captured instance.
    private static WebView sWebView;
    private static android.content.MutableContextWrapper sWebCtx;

    // Pending callback for a WebView <input type="file"> picker (#98). Android
    // WebViews drop file-input taps unless we override onShowFileChooser, launch
    // a picker, and hand the chosen Uri(s) back through this callback.
    // Static (#210): the chrome client outlives any single activity.
    private static ValueCallback<Uri[]> filePathCallback;
    private static final int REQUEST_FILE_CHOOSER = 0xF11E;

    // When true, the web UI has explicitly asked for the system bars to be
    // visible (e.g. reader menu is open). onWindowFocusChanged respects this
    // so the bars don't immediately snap back to hidden on the next focus
    // event. Cleared again when the web UI calls hideSystemBars().
    // Static (#210): the preference must survive activity recreation.
    private static boolean systemBarsRequested = false;

    // #426: true while the WebView shows reader.html. The reader hides the
    // navigation bar too (the white gesture handle glares on the Dark theme);
    // every other page keeps it visible. Set on each main-frame navigation.
    private static volatile boolean sReaderOpen = false;

    // #443: the status bar shows everywhere except inside a book (reader or player),
    // same as HomeForge.
    private static volatile boolean sBookOpen = false;
    // Dark page -> light status bar icons. The page reports it (setDarkPage).
    private static volatile boolean sDarkPage = true;
    // Status bar height in CSS px, for the page's own top padding and fade.
    private static volatile float sStatusInsetCss = 0f;

    static boolean isReaderUrl(String url) {
        return url != null && url.contains("reader.html");
    }

    static boolean isBookUrl(String url) {
        return isReaderUrl(url) || (url != null && url.contains("player.html"));
    }

    // Called from the WebView client on every main-frame navigation.
    static void onMainUrlChanged(String url) {
        boolean reader = isReaderUrl(url), book = isBookUrl(url);
        // Only GreatReads pages report their theme; the old shelf at :8090/ is always dark.
        boolean shelf = !book && url != null && !url.contains("/greatreads");
        if (shelf && !sDarkPage) {
            sDarkPage = true;
            MainActivity s = cur();
            if (s != null) s.runOnUiThread(s::applyImmersive);
        }
        if (reader == sReaderOpen && book == sBookOpen) return;
        sReaderOpen = reader;
        sBookOpen = book;
        // Only the reader asks for the bars (its search box); that ends with the page.
        systemBarsRequested = false;
        MainActivity a = cur();
        if (a != null) a.runOnUiThread(a::applyImmersive);
    }

    // Weak self-reference so PlaybackService (same process) can route media
    // button / notification actions back into the WebView's <audio> via JS,
    // and so the retained WebView's clients/bridge (#210) always act on the
    // CURRENT activity.
    private static WeakReference<MainActivity> sRef;

    static MainActivity cur() {
        return (sRef != null) ? sRef.get() : null;
    }

    // Called from PlaybackService's MediaSession callback. `action` is one of
    // play / pause / next / prev / forward / backward / seek:<ms>. Forwarded
    // to window.__mediaControl in player.js, which drives the <audio> element.
    // Targets the retained WebView directly (#210) so lock-screen / headphone
    // controls keep working even mid-recreation, when no activity is current.
    static void dispatchMedia(final String action) {
        final WebView wv = sWebView;
        if (wv == null || action == null) return;
        // action is a fixed vocabulary (ascii + digits); single-quote safe.
        wv.post(() -> wv.evaluateJavascript(
            "window.__mediaControl && window.__mediaControl('" + action + "')", null));
    }

    private static void startMediaService(android.content.Context c, Intent i) {
        try {
            if (PlaybackService.ACTION_STOP.equals(i.getAction())) {
                c.startService(i);  // not foreground — service will stop itself
            } else if (android.os.Build.VERSION.SDK_INT >= 26) {
                c.startForegroundService(i);
            } else {
                c.startService(i);
            }
        } catch (Exception e) {
            android.util.Log.e("Ereader", "startMediaService failed", e);
        }
    }

    // Page-driven window state that must survive activity recreation (#210):
    // the reader asks for these once on boot; a fold would otherwise silently
    // drop them with the old window.
    private static boolean keepScreenOnWanted = false;
    private static float brightnessWanted = -1f;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        NativeDiag.installCrashHandler(this);   // #337: first thing, so a crash below is caught too

        // #207: a fold-posture/display switch could spawn a SECOND MainActivity
        // while the first stayed alive — its WebView kept playing audio (the
        // foreground PlaybackService keeps the process hot) while this new one
        // rehydrated into a paused player at a stale position. launchMode=
        // singleTask (manifest) prevents the second instance; this guard
        // finishes any older survivor (and with it, its WebView's audio) if one
        // slips through anyway.
        MainActivity prev = (sRef != null) ? sRef.get() : null;
        if (prev != null && prev != this && !prev.isFinishing()) {
            prev.finish();
        }

        sRef = new WeakReference<>(this);

        // Android 13+ gates notifications (incl. the media-control notification
        // that backs lock-screen / headphone controls) behind a runtime grant.
        if (android.os.Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS)
                    != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(
                new String[]{ android.Manifest.permission.POST_NOTIFICATIONS }, 1);
        }

        // System bars: the STATUS bar (clock / battery / wifi) shows on every page
        // except inside a book (#443), and the NAVIGATION bar (gesture pill) on
        // every page except the reader. applyImmersive() (also re-run on focus /
        // config changes) is the single place that drives this.
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_FORCE_NOT_FULLSCREEN);

        // Edge-to-edge. On API 30+ we use setDecorFitsSystemWindows(false)
        // instead of FLAG_LAYOUT_NO_LIMITS: NO_LIMITS pins the status bar into a
        // transparent-but-PRESENT state that the InsetsController can't hide
        // (the clock/battery icons stay drawn). setDecorFitsSystemWindows gives
        // the same edge-to-edge layout while still letting us hide it outright.
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.R) {
            getWindow().setDecorFitsSystemWindows(false);
        } else {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS);
        }

        // Make both bars chrome-less: transparent, no contrast scrim, no divider
        // — so the visible nav bar shows only the gesture pill, and the status
        // bar (on the rare transient swipe-reveal) carries no background.
        getWindow().setStatusBarColor(Color.TRANSPARENT);
        getWindow().setNavigationBarColor(Color.TRANSPARENT);
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.P) {
            getWindow().setNavigationBarDividerColor(Color.TRANSPARENT);
        }
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.Q) {
            getWindow().setNavigationBarContrastEnforced(false);
        }

        // Resize the content for the soft keyboard so the in-book search box
        // stays above it (releaseImmersive() re-fits the decor to make this work
        // under edge-to-edge).
        getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);

        // Cutout mode
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.P) {
            WindowManager.LayoutParams layoutParams = getWindow().getAttributes();
            layoutParams.layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
            getWindow().setAttributes(layoutParams);
        }

        // #432: under BEHAVIOR_DEFAULT a system gesture in the reader (edge-swipe
        // back, swipe from the bottom) fires AND reveals the hidden nav bar, which
        // then stays. Watch the insets and tuck the gesture pill away again.
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.R) {
            getWindow().getDecorView().setOnApplyWindowInsetsListener((v, insets) -> {
                noteStatusInset(insets.getInsetsIgnoringVisibility(WindowInsets.Type.statusBars()).top);
                if (sReaderOpen && !systemBarsRequested
                        && insets.isVisible(WindowInsets.Type.navigationBars())) {
                    v.removeCallbacks(rehideNavBar);
                    v.postDelayed(rehideNavBar, REHIDE_NAV_DELAY_MS);
                }
                // Keep the reader's search box above the keyboard. Ours to do: from target 35
                // Android ignores setDecorFitsSystemWindows(true) (#482).
                View content = findViewById(android.R.id.content);
                if (content != null) content.setPadding(0, 0, 0, systemBarsRequested
                    ? insets.getInsets(WindowInsets.Type.navigationBars() | WindowInsets.Type.ime()).bottom : 0);
                return v.onApplyWindowInsets(insets);
            });
        } else {
            // No insets API for a hidden-or-shown bar before 30: use the platform's height.
            int id = getResources().getIdentifier("status_bar_height", "dimen", "android");
            if (id != 0) noteStatusInset(getResources().getDimensionPixelSize(id));
        }

        // #210/#240: re-apply page-driven window state that lived on the previous
        // activity's window (recreation gets a fresh window with default flags) —
        // keep-awake + the physical-session screen brightness — BEFORE the WebView
        // attaches, so a fold-triggered recreate doesn't flash to system/auto
        // brightness. Also re-asserted in onResume + onConfigurationChanged.
        applyWindowPowerState();

        // #210: adopt the retained WebView if one exists (fold/recreation) —
        // NO reload, the live page carries over. Only a truly fresh process
        // builds the WebView and loads "/" (where #198 rehydration applies).
        if (sWebView == null) {
            sWebCtx = new android.content.MutableContextWrapper(this);
            webView = createRetainedWebView(sWebCtx);
            sWebView = webView;
            setContentView(webView);
            // #275: decide the entry load HERE rather than optimistically hitting the
            // remote host and hoping the fallbacks catch it. Fully offline, the old
            // path ended with an empty document — and since the WebView paints
            // Color.BLACK behind it, that is the black screen. Offline we go straight
            // to the bundled offline Home instead of touching the network at all.
            boolean netUp = isOnline(this);
            // #337: why the previous process ended, logged ahead of this launch.
            NativeDiag.noteProcessExits(this);
            NativeDiag.note(getApplicationContext(), "cold_launch", NativeDiag.d("online", netUp));
            // #370: ask the SERVER, not the radio. Radio down → straight to offline
            // Home; radio up → probe (<=3s) then load live or offline accordingly.
            final android.content.Context appCtx = getApplicationContext();
            final WebView wv0 = webView;
            if (!netUp) {
                serverUp = false;
                if (sClient != null) sClient.forceOffline();
                wv0.loadUrl(HOME_URL);
                startProbing(appCtx);
            } else {
                new Thread(() -> {
                    // Cold start: the one 3s probe decides the first load. A single
                    // failure doesn't mark the server down (needs 2), but the first
                    // page still falls back to offline Home; the 5s re-probe then
                    // flips back live quickly if it was only a blip.
                    final boolean probeOk = runProbe(appCtx);
                    wv0.post(() -> {
                        if (probeOk || serverUp) {
                            wv0.loadUrl("http://100.69.184.113:8090/");
                        } else {
                            if (sClient != null) sClient.forceOffline();
                            wv0.loadUrl(HOME_URL);
                        }
                    });
                    startProbing(appCtx);
                }).start();
            }
        } else {
            sWebCtx.setBaseContext(this);
            webView = sWebView;
            android.view.ViewGroup parent = (android.view.ViewGroup) webView.getParent();
            if (parent != null) parent.removeView(webView);
            setContentView(webView);
        }
    }

    // Build + fully wire the app's single retained WebView (#210). Static so
    // nothing here captures the creating activity: clients and the JS bridge
    // reach the CURRENT activity via cur()/sRef, or use the app context.
    private static WebView createRetainedWebView(android.content.MutableContextWrapper ctx) {
        final android.content.Context app = ctx.getApplicationContext();

        // Anonymous WebView subclass that suppresses the text-selection
        // floating toolbar (Copy / Share / Select All / Read Aloud / Web
        // Search) WITHOUT breaking selection itself.
        //
        // History of attempts:
        //   1. Returning null from startActionMode: kills the toolbar but
        //      ALSO breaks long-press selection on Chromium WebView — the
        //      selection engine depends on the ActionMode lifecycle to
        //      hand off touch state, so selecting becomes glitchy /
        //      impossible.
        //   2. mode.hide(Long.MAX_VALUE) alone: toolbar flickers back in
        //      because Chromium re-invalidates the action mode on every
        //      selectionchange.
        //
        // Working approach: wrap the caller's callback so:
        //   - onCreateActionMode / onPrepareActionMode return true but
        //     strip every menu item, so even if the toolbar surfaces it
        //     has nothing to show.
        //   - We also call mode.hide(Long.MAX_VALUE) on create/prepare to
        //     keep it invisible.
        //   - We forward onDestroyActionMode so Chromium's bookkeeping
        //     stays consistent and selection remains live.
        WebView wv = new WebView(ctx) {
            @Override
            public ActionMode startActionMode(ActionMode.Callback callback) {
                return super.startActionMode(wrapEmptyMenu(callback));
            }
            @Override
            public ActionMode startActionMode(ActionMode.Callback callback, int type) {
                return super.startActionMode(wrapEmptyMenu(callback), type);
            }
        };
        wv.setBackgroundColor(Color.BLACK);
        wv.setFitsSystemWindows(false);
        wv.setScrollBarStyle(View.SCROLLBARS_INSIDE_OVERLAY);

        WebSettings webSettings = wv.getSettings();
        webSettings.setJavaScriptEnabled(true);
        webSettings.setDomStorageEnabled(true);
        webSettings.setAllowFileAccess(true);
        webSettings.setAllowContentAccess(true);
        webSettings.setBuiltInZoomControls(false);
        webSettings.setDisplayZoomControls(false);
        webSettings.setSupportZoom(false);
        webSettings.setLoadWithOverviewMode(true);
        webSettings.setUseWideViewPort(true);
        // Auto-update: never serve stale HTML/JS/CSS from the WebView's disk
        // cache. Combined with the server's Cache-Control: no-store, this makes
        // edits to web/*.html show up the next time the app is opened.
        webSettings.setCacheMode(WebSettings.LOAD_NO_CACHE);
        // Allow <audio>/<video> to autoplay without a user gesture so ambient
        // reading music starts the moment an ebook opens. (#32)
        webSettings.setMediaPlaybackRequiresUserGesture(false);
        wv.clearCache(true);

        sClient = new OfflineShellWebViewClient(app);
        wv.setWebViewClient(sClient);
        // Custom chrome client so <input type="file"> (e.g. book-cover Upload on
        // the Books page) actually opens the system photo picker. (#98)
        wv.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view,
                                             ValueCallback<Uri[]> callback,
                                             FileChooserParams params) {
                MainActivity a = cur();
                if (a == null) return false;
                // Drop any previous pending callback (cancel it) before storing ours.
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                }
                filePathCallback = callback;
                try {
                    // createIntent() honors accept="image/*" + multiple from the
                    // page; wrap in a chooser so the user can pick gallery/files.
                    Intent intent = params.createIntent();
                    intent.addCategory(Intent.CATEGORY_OPENABLE);
                    a.startActivityForResult(Intent.createChooser(intent, "Select image"),
                                             REQUEST_FILE_CHOOSER);
                    return true;
                } catch (Exception e) {
                    filePathCallback = null;
                    return false;   // let the WebView know we couldn't open a picker
                }
            }
        });

        // JS bridge: lets reader.html show/hide the Android system bars so
        // the user can use system gestures (swipe up to go home, etc) when
        // the in-app reader menu is open. Exposed as `window.Android`.
        wv.addJavascriptInterface(new JsBridge(app), "Android");

        // Hand off any non-HTML download (e.g. the APK self-update URL) to the
        // system DownloadManager instead of silently dropping it. Guard
        // against non-http(s) schemes (blob:, data:, file:) — DownloadManager
        // throws IllegalArgumentException on those, which would crash the
        // WebView process.
        wv.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent,
                                        String contentDisposition,
                                        String mimetype, long contentLength) {
                if (url == null) return;
                if (!url.startsWith("http://") && !url.startsWith("https://")) return;
                DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                String filename = URLUtil.guessFileName(url, contentDisposition, mimetype);
                req.setMimeType(mimetype);
                req.setNotificationVisibility(
                    DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                req.setDestinationInExternalPublicDir(
                    Environment.DIRECTORY_DOWNLOADS, filename);
                DownloadManager dm = (DownloadManager) app.getSystemService(DOWNLOAD_SERVICE);
                dm.enqueue(req);
            }
        });

        return wv;
    }

    // Return the picked image Uri(s) to the WebView's file input. Always pass a
    // value back (null on cancel) or the input stays stuck and won't reopen. (#98)
    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == REQUEST_FILE_CHOOSER) {
            if (filePathCallback != null) {
                Uri[] results = WebChromeClient.FileChooserParams.parseResult(resultCode, data);
                filePathCallback.onReceiveValue(results);
                filePathCallback = null;
            }
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    // ---- Offline app shell (#23) ----
    // When the device has no network, serve the bundled copy of the web shell
    // (HTML/JS/CSS + vendored pdf.js/jszip/hls.js) from APK assets/web so the
    // app still launches and cached books still open. When ONLINE we return
    // null → the WebView loads live from the server exactly as before, so web
    // edits keep showing up without an APK rebuild. API / cover / GreatReads
    // requests are never bundled: offline they fail and the page's own
    // IndexedDB fallbacks take over. The bundled shell is staged into
    // assets/web by build-app.sh from web/.
    private static final String SHELL_HOST = "100.69.184.113";
    private static final String HOME_URL = "http://" + SHELL_HOST + ":8090/greatreads/";
    // #361: offline shows the REAL server-rendered Home, replayed from a native
    // write-through HTTP cache (see OfflineShellWebViewClient) under filesDir.
    private static final int SHELL_PORT = 8090;
    private static final long CACHE_MAX_BYTES = 15L * 1024 * 1024;
    private static final String CACHE_DIR = "offline-cache";
    private static final String NO_COPY_HTML =
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        + "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        + "<title>GreatReads</title></head>"
        + "<body style=\"font-family:sans-serif;padding:2rem;text-align:center;color:#444\">"
        + "<p>No offline copy yet — open GreatReads once while online.</p></body></html>";
    // The client owning the retained WebView, so resume/watchdog paths can force
    // the bundled shell for the next load instead of waiting out a TCP timeout.
    private static OfflineShellWebViewClient sClient;

    // #211: the WebView's render process died (fold/OOM). The retained view is
    // now a frozen brick — it ignores taps, JS, even loadUrl — and the OS
    // default for an unhandled renderer death is to kill the whole app (which
    // then relaunched into the same trap). Drop the corpse, build a fresh
    // retained WebView, and land on Home.
    static void recoverFromRenderGone(WebView dead) {
        try {
            android.view.ViewParent p = dead.getParent();
            if (p instanceof android.view.ViewGroup) ((android.view.ViewGroup) p).removeView(dead);
        } catch (Exception ignored) {}
        try { dead.destroy(); } catch (Exception ignored) {}
        if (sWebView == dead) sWebView = null;
        MainActivity a = cur();
        if (a == null || a.isFinishing()) return;   // next onCreate builds fresh → "/" → Home
        if (sWebCtx == null) sWebCtx = new android.content.MutableContextWrapper(a);
        sWebCtx.setBaseContext(a);
        WebView wv = createRetainedWebView(sWebCtx);
        sWebView = wv;
        a.webView = wv;
        a.setContentView(wv);
        wv.loadUrl(HOME_URL);
    }

    // Static (#210): the client lives on the retained WebView, so it must not
    // capture any activity — assets/connectivity come from the app context, and
    // the forced-offline latch lives here (it was an activity field).
    private static class OfflineShellWebViewClient extends WebViewClient {
        private final android.content.Context app;
        // Set when the main page failed to load from the network (offline, or
        // the host is unreachable even though ConnectivityManager reports
        // "online"). While true, shouldInterceptRequest serves the bundled
        // shell even if isOnline() is true — so we recover regardless of the
        // connectivity read. Reset on the next successful page load. (#23)
        private volatile boolean forcedOfflineReload = false;

        // True while the current main-frame page is a cached/bundled copy rather
        // than a live load. Keeps onPageFinished from clearing the latch for it.
        private volatile boolean servedOfflineMain = false;

        OfflineShellWebViewClient(android.content.Context app) { this.app = app; }

        boolean isShowingOfflineCopy() { return servedOfflineMain; }
        void clearForce() { forcedOfflineReload = false; servedOfflineMain = false; }

        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            try {
                if (request == null || !"GET".equalsIgnoreCase(request.getMethod())) return null;
                Uri url = request.getUrl();
                if (url == null || !SHELL_HOST.equals(url.getHost())) return null;
                boolean mainFrame = request.isForMainFrame();
                // #370: "online" means the SERVER answered the last probe, not that the
                // radio is up. Down → bundle/cache immediately, no connect-timeout waits.
                boolean online = serverUp;
                String path = url.getPath();
                if (path == null) path = "";
                // NOTE: the root URL ("http://host:8090") has an EMPTY path, not "/".
                boolean rootish = path.isEmpty() || path.equals("/") || path.equals("/index.html");
                if (mainFrame) servedOfflineMain = false;

                // Online and healthy → everything outside the cache scope loads live
                // (preserves live-reload of the web shell).
                if (online && !forcedOfflineReload && !(url.getPort() == SHELL_PORT && path.startsWith("/greatreads"))) {
                    return null;
                }
                // #361: offline (or forced), the root main frame is the real Home.
                if (mainFrame && rootish) {
                    url = Uri.parse(HOME_URL);
                    path = url.getPath();
                }

                if (url.getPort() == SHELL_PORT && path.startsWith("/greatreads")
                        && isCacheableRequest(request)) {
                    // Live first when the network is up. Once a main-frame load has
                    // failed (latch set) only main-frame requests retry live, so
                    // sub-resources don't each wait out a timeout, and the session
                    // returns to live pages as soon as the server answers.
                    if (online && (!forcedOfflineReload || mainFrame)) {
                        try {
                            // liveFetch clears the latch itself on ANY HTTP answer.
                            return liveFetch(request, url, mainFrame);   // null → WebView handles it
                        } catch (IOException netFail) {
                            NativeDiag.note(app, "live_fetch_fail", NativeDiag.d(
                                "url", url.toString(), "err", String.valueOf(netFail)));
                            if (mainFrame) forcedOfflineReload = true;
                        }
                    }
                    WebResourceResponse cached = readCache(url.toString(), mainFrame);
                    if (cached == null && mainFrame) {
                        cached = readCache(HOME_URL, true);
                        if (cached == null) {
                            NativeDiag.note(app, "cache_miss_nohome", NativeDiag.d("url", url.toString()));
                            servedOfflineMain = true;
                            return htmlResponse(NO_COPY_HTML);
                        }
                    }
                    if (cached != null) {
                        if (mainFrame) servedOfflineMain = true;
                        return cached;
                    }
                    // Sub-resource with no cached copy: fail fast instead of a timeout.
                    return new WebResourceResponse("text/plain", "utf-8", 504, "Offline",
                        new java.util.HashMap<String, String>(),
                        new java.io.ByteArrayInputStream(new byte[0]));
                }

                if (online && !forcedOfflineReload) return null;
                if (mainFrame) {
                    NativeDiag.note(app, "intercept", NativeDiag.d(
                        "requested", url.getPath(), "serving", path,
                        "online", online, "forced", forcedOfflineReload));
                }
                String assetPath = "web" + path;   // e.g. web/reader.html, web/vendor/pdf.min.js
                try {
                    InputStream is = app.getAssets().open(assetPath);
                    String mime = mimeFor(path);
                    if (mainFrame) servedOfflineMain = true;
                    android.util.Log.i("EreaderOffline", "served from bundle: " + path);
                    return new WebResourceResponse(mime, isTextMime(mime) ? "utf-8" : null, is);
                } catch (IOException notBundled) {
                    // Not part of the shell (API, covers, /greatreads/, …) → the page
                    // handles offline. #370: with the server known-down, fail fast
                    // instead of waiting out a connect timeout per request.
                    if (!serverUp) {
                        return new WebResourceResponse("text/plain", "utf-8", 504, "Offline",
                            new java.util.HashMap<String, String>(),
                            new java.io.ByteArrayInputStream(new byte[0]));
                    }
                    android.util.Log.i("EreaderOffline", "not bundled (network): " + path);
                    if (mainFrame) {
                        NativeDiag.note(app, "intercept_passthru", NativeDiag.d("path", path));
                    }
                    return null;
                }
            } catch (Exception e) {
                return null;
            }
        }

        // ---- #361 native write-through cache (a hand-rolled service worker) ----
        // Real service workers cannot register on a plain-http IP origin, and a
        // localhost server would change the origin (orphaning cached books in
        // IndexedDB). So GETs under /greatreads on :8090 are fetched natively while
        // online and written to filesDir/offline-cache; offline they are replayed.

        private static boolean isCacheableRequest(WebResourceRequest request) {
            java.util.Map<String, String> h = request.getRequestHeaders();
            if (h != null) {
                for (java.util.Map.Entry<String, String> e : h.entrySet()) {
                    String k = e.getKey() == null ? "" : e.getKey().toLowerCase();
                    String v = e.getValue() == null ? "" : e.getValue().toLowerCase();
                    if (k.equals("range") || k.equals("upgrade")) return false;
                    if (k.equals("accept") && (v.startsWith("audio/") || v.startsWith("video/")
                            || v.contains("text/event-stream"))) return false;
                }
            }
            String p = request.getUrl().getPath();
            p = p == null ? "" : p.toLowerCase();
            String[] media = {".mp3", ".m4a", ".m4b", ".mp4", ".webm", ".ogg", ".opus", ".flac",
                              ".wav", ".mkv", ".m3u8", ".ts", ".epub", ".pdf", ".zip"};
            for (String ext : media) if (p.endsWith(ext)) return false;
            return true;
        }

        private java.io.File cacheDir() {
            java.io.File d = new java.io.File(app.getFilesDir(), CACHE_DIR);
            if (!d.isDirectory()) d.mkdirs();
            return d;
        }

        private static String sha1(String s) throws IOException {
            try {
                byte[] d = java.security.MessageDigest.getInstance("SHA-1")
                    .digest(s.getBytes("UTF-8"));
                StringBuilder sb = new StringBuilder();
                for (byte b : d) sb.append(String.format("%02x", b));
                return sb.toString();
            } catch (java.security.NoSuchAlgorithmException e) {
                throw new IOException(e);
            }
        }

        private static WebResourceResponse htmlResponse(String html) {
            try {
                return new WebResourceResponse("text/html", "utf-8",
                    new java.io.ByteArrayInputStream(html.getBytes("UTF-8")));
            } catch (java.io.UnsupportedEncodingException e) {
                return null;
            }
        }

        // Interned per-key locks: writers and readers of one cache entry serialise.
        private static final java.util.concurrent.ConcurrentHashMap<String, Object> KEY_LOCKS =
            new java.util.concurrent.ConcurrentHashMap<>();
        private static final Object TRIM_LOCK = new Object();
        private static final long CACHE_TOTAL_MAX = 200L * 1024 * 1024;

        private static Object keyLock(String key) {
            Object fresh = new Object();
            Object prev = KEY_LOCKS.putIfAbsent(key, fresh);
            return prev != null ? prev : fresh;
        }

        // One file per entry: [writeUTF mime][writeUTF charset][writeUTF url][body].
        // Body and meta therefore can never disagree. Written to a unique temp
        // file in the cache dir, then renamed into place.
        private void writeEntry(String key, String mime, String charset, String url, byte[] body)
                throws IOException {
            java.io.File dir = cacheDir();
            synchronized (keyLock(key)) {
                java.io.File tmp = java.io.File.createTempFile("grcache-", ".tmp", dir);   // #375: prefix must be >= 3 chars
                boolean ok = false;
                try {
                    java.io.FileOutputStream fo = new java.io.FileOutputStream(tmp);
                    try {
                        java.io.DataOutputStream out = new java.io.DataOutputStream(
                            new java.io.BufferedOutputStream(fo));
                        out.writeUTF(mime == null ? "" : mime);
                        out.writeUTF(charset == null ? "" : charset);
                        out.writeUTF(url);
                        out.write(body);
                        out.flush();
                        fo.getFD().sync();
                    } finally { fo.close(); }
                    java.io.File dest = new java.io.File(dir, key + ".bin");
                    if (!tmp.renameTo(dest)) throw new IOException("rename failed: " + dest);
                    ok = true;
                } finally {
                    if (!ok) tmp.delete();
                }
            }
            trimCache(dir);
        }

        // Keep the cache dir <= 200 MB: delete least-recently-modified entries
        // first, never the Home entry. (Stale pre-hardening .body/.meta files and
        // abandoned temp files are ordinary candidates.)
        private static void trimCache(java.io.File dir) {
            synchronized (TRIM_LOCK) {
                try {
                    java.io.File[] all = dir.listFiles();
                    if (all == null) return;
                    String homeName = sha1(HOME_URL) + ".bin";
                    long now = System.currentTimeMillis();
                    long total = 0;
                    java.util.List<java.io.File> victims = new java.util.ArrayList<>();
                    for (java.io.File f : all) {
                        if (!f.isFile()) continue;
                        // A temp file younger than an hour is a write in progress.
                        if (f.getName().endsWith(".tmp") && now - f.lastModified() < 3600_000L) continue;
                        total += f.length();
                        if (!f.getName().equals(homeName)) victims.add(f);
                    }
                    if (total <= CACHE_TOTAL_MAX) return;
                    java.util.Collections.sort(victims, new java.util.Comparator<java.io.File>() {
                        @Override public int compare(java.io.File x, java.io.File y) {
                            return Long.compare(x.lastModified(), y.lastModified());
                        }
                    });
                    for (java.io.File f : victims) {
                        if (total <= CACHE_TOTAL_MAX) break;
                        long len = f.length();
                        if (f.delete()) total -= len;
                    }
                } catch (Exception ignored) { }
            }
        }

        private static boolean isCacheableType(String mime) {
            if (mime == null) return false;
            String m = mime.trim().toLowerCase();
            return m.equals("text/html") || m.equals("text/css")
                || m.contains("javascript") || m.contains("ecmascript")
                || m.equals("application/json")
                || m.startsWith("font/") || m.contains("font")
                || m.startsWith("image/");
        }

        private static boolean isFontPath(String path) {
            String p = path.toLowerCase();
            return p.endsWith(".woff2") || p.endsWith(".woff") || p.endsWith(".ttf")
                || p.endsWith(".otf") || p.endsWith(".eot") || p.endsWith(".svg");
        }

        // Fetch natively. Returns a response (storing it when it is a cacheable
        // 200), or null when the server answered anything other than 200 (the
        // WebView re-fetches it). Throws IOException on connect/read failure.
        // Any HTTP answer from a main-frame fetch proves the server is up, so it
        // clears the forced-offline latch.
        private WebResourceResponse liveFetch(WebResourceRequest request, Uri url, boolean mainFrame)
                throws IOException {
            java.net.HttpURLConnection c = null;
            boolean keepOpen = false;
            try {
                c = (java.net.HttpURLConnection) new java.net.URL(url.toString()).openConnection();
                c.setRequestMethod("GET");
                c.setConnectTimeout(5000);
                c.setReadTimeout(15000);
                c.setInstanceFollowRedirects(false);
                java.util.Map<String, String> h = request.getRequestHeaders();
                if (h != null) {
                    for (java.util.Map.Entry<String, String> e : h.entrySet()) {
                        String k = e.getKey();
                        if (k == null) continue;
                        String lk = k.toLowerCase();
                        // Cookie is re-added from CookieManager; Accept-Encoding is left
                        // to HttpURLConnection (it gunzips transparently); conditional
                        // headers would give a 304 we cannot cache.
                        if (lk.equals("host") || lk.equals("cookie") || lk.equals("accept-encoding")
                                || lk.equals("connection") || lk.equals("range")
                                || lk.equals("if-none-match") || lk.equals("if-modified-since")) continue;
                        c.setRequestProperty(k, e.getValue());
                    }
                }
                android.webkit.CookieManager cm = android.webkit.CookieManager.getInstance();
                String cookie = cm.getCookie(url.toString());
                if (cookie != null && !cookie.isEmpty()) c.setRequestProperty("Cookie", cookie);

                int code = c.getResponseCode();
                setServerUp(app, "live_fetch");   // #370: any HTTP answer = host is up
                if (mainFrame) forcedOfflineReload = false;   // the server answered
                if (code != 200) return null;       // 3xx/4xx/5xx: let WebView handle it

                java.util.List<String> setCookies = new java.util.ArrayList<>();
                for (java.util.Map.Entry<String, java.util.List<String>> e : c.getHeaderFields().entrySet()) {
                    if (e.getKey() != null && e.getKey().equalsIgnoreCase("Set-Cookie")) {
                        setCookies.addAll(e.getValue());
                    }
                }
                for (String sc : setCookies) cm.setCookie(url.toString(), sc);
                if (!setCookies.isEmpty()) cm.flush();

                long declared = c.getContentLengthLong();
                String ct = c.getContentType();
                String mime = null, charset = null;
                if (ct != null) {
                    String[] parts = ct.split(";");
                    mime = parts[0].trim();
                    for (int i = 1; i < parts.length; i++) {
                        String part = parts[i].trim();
                        if (part.toLowerCase().startsWith("charset=")) {
                            charset = part.substring(8).trim().replace("\"", "");
                        }
                    }
                }
                String cacheControl = c.getHeaderField("Cache-Control");
                String disposition = c.getHeaderField("Content-Disposition");
                String transferEnc = c.getHeaderField("Transfer-Encoding");
                boolean chunked = transferEnc != null && transferEnc.toLowerCase().contains("chunked");

                java.util.Map<String, String> rh = new java.util.HashMap<>();
                if (cacheControl != null) rh.put("Cache-Control", cacheControl);
                if (disposition != null) rh.put("Content-Disposition", disposition);

                // #377: :8090 serves Font Awesome webfonts as application/octet-stream;
                // cache by extension and store/serve them with a proper mime.
                String urlPath = String.valueOf(url.getPath());
                boolean fontByExt = isFontPath(urlPath);
                if (fontByExt) mime = mimeFor(urlPath);
                boolean cacheable = (fontByExt || isCacheableType(mime)) && disposition == null && !chunked
                    && declared <= CACHE_MAX_BYTES;
                if (!cacheable) {
                    // Streaming / download / unknown type: never buffer, never cache.
                    keepOpen = true;
                    return passthrough(c, c.getInputStream(), mime != null && !mime.isEmpty()
                        ? mime : mimeFor(String.valueOf(url.getPath())), charset, rh);
                }

                InputStream in = c.getInputStream();
                java.io.ByteArrayOutputStream buf = new java.io.ByteArrayOutputStream(
                    declared > 0 ? (int) declared : 32 * 1024);
                byte[] chunk = new byte[16 * 1024];
                int n;
                boolean overflow = false;
                while ((n = in.read(chunk)) != -1) {
                    buf.write(chunk, 0, n);
                    if (buf.size() > CACHE_MAX_BYTES) { overflow = true; break; }
                }
                if (overflow) {
                    // Too big to cache: stream the rest straight through, uncached.
                    keepOpen = true;
                    InputStream joined = new java.io.SequenceInputStream(
                        new java.io.ByteArrayInputStream(buf.toByteArray()), in);
                    return passthrough(c, joined, mime, charset, rh);
                }
                byte[] body = buf.toByteArray();
                try {
                    writeEntry(sha1(url.toString()), mime, charset, url.toString(), body);
                } catch (Exception storeFail) {
                    NativeDiag.note(app, "cache_store_fail", NativeDiag.d(
                        "url", url.toString(), "err", String.valueOf(storeFail)));
                }
                return new WebResourceResponse(mime, charset, 200, "OK", rh,
                    new java.io.ByteArrayInputStream(body));
            } finally {
                if (c != null && !keepOpen) try { c.disconnect(); } catch (Exception ignored) {}
            }
        }

        // Stream the connection straight to the WebView; disconnect on close.
        private static WebResourceResponse passthrough(final java.net.HttpURLConnection c,
                InputStream in, String mime, String charset, java.util.Map<String, String> rh) {
            InputStream wrapped = new java.io.FilterInputStream(in) {
                @Override public void close() throws IOException {
                    try { super.close(); } finally { c.disconnect(); }
                }
            };
            return new WebResourceResponse(mime, charset, 200, "OK", rh, wrapped);
        }

        // Replay a cached copy, or null if there is none. A main-frame HTML copy
        // gets gr-offline injected right after <head> so the page can hide
        // live-only sections and show the Offline pill.
        private WebResourceResponse readCache(String url, boolean mainFrame) {
            java.io.DataInputStream in = null;
            try {
                String key = sha1(url);
                java.io.File entry = new java.io.File(cacheDir(), key + ".bin");
                String mime, charset;
                byte[] htmlBytes = null;
                synchronized (keyLock(key)) {
                    if (!entry.isFile()) return null;
                    in = new java.io.DataInputStream(new java.io.BufferedInputStream(
                        new java.io.FileInputStream(entry)));
                    mime = in.readUTF();
                    charset = in.readUTF();
                    in.readUTF();   // original url
                    if (mime.isEmpty()) mime = "application/octet-stream";
                    if (charset.isEmpty()) charset = null;
                    entry.setLastModified(System.currentTimeMillis());   // LRU touch
                    if (mainFrame && mime.toLowerCase().contains("html")) {
                        java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
                        byte[] b = new byte[16 * 1024];
                        int n;
                        while ((n = in.read(b)) != -1) out.write(b, 0, n);
                        htmlBytes = out.toByteArray();
                    }
                }
                NativeDiag.note(app, "cache_serve", NativeDiag.d(
                    "url", url, "main", mainFrame, "bytes", entry.length()));
                if (htmlBytes != null) {
                    // ISO-8859-1 round-trips any bytes, and the injected tag is ASCII.
                    String html = new String(htmlBytes, "ISO-8859-1");
                    String tag = "<script>document.documentElement.classList.add('gr-offline');</script>";
                    java.util.regex.Matcher hm = java.util.regex.Pattern
                        .compile("<head[^>]*>", java.util.regex.Pattern.CASE_INSENSITIVE).matcher(html);
                    if (hm.find()) {
                        html = html.substring(0, hm.end()) + tag + html.substring(hm.end());
                    } else {
                        html = tag + html;
                    }
                    in.close();
                    return new WebResourceResponse(mime, charset,
                        new java.io.ByteArrayInputStream(html.getBytes("ISO-8859-1")));
                }
                // The stream is positioned at the body; the file is replaced by
                // rename, so an open handle keeps reading the old inode safely.
                return new WebResourceResponse(mime, charset, in);
            } catch (Exception e) {
                if (in != null) try { in.close(); } catch (IOException ignored) {}
                NativeDiag.note(app, "cache_read_fail", NativeDiag.d("url", url, "err", String.valueOf(e)));
                return null;
            }
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            // Main page couldn't load from the network (offline, or the host is
            // unreachable while the device still reports connectivity). Fall back
            // to the bundled shell by reloading the SAME http URL — shouldInter-
            // ceptRequest then serves it from assets, keeping the origin (so the
            // IndexedDB cache stays visible). Guard against a reload loop.
            if (request != null && request.isForMainFrame()) {
                // #370: a real main-frame load failure on the host counts as down at once.
                Uri ef = request.getUrl();
                if (ef != null && SHELL_HOST.equals(ef.getHost())) markServerDownNow(app);
                NativeDiag.note(app, "load_error", NativeDiag.d(
                    "url", String.valueOf(request.getUrl()),
                    "code", (error != null ? error.getErrorCode() : 0),
                    "desc", (error != null ? String.valueOf(error.getDescription()) : ""),
                    "already_forced", forcedOfflineReload));
            }
            if (request != null && request.isForMainFrame() && !forcedOfflineReload) {
                forcedOfflineReload = true;
                // Retry the URL that actually FAILED, not the root — reloading
                // root dumped the user on Home mid-book whenever a transient
                // blip (e.g. Tailscale reconnecting right after unlock) broke a
                // WebView-initiated reload of reader.html/player.html (#198).
                // Only retry same-URL when the bundled shell or the page cache can
                // serve that path (/greatreads/… falls back to the cached Home);
                // otherwise land on Home, which serves from cache while forced.
                String target = HOME_URL;
                Uri failed = request.getUrl();
                if (failed != null && SHELL_HOST.equals(failed.getHost())) {
                    String path = failed.getPath();
                    if (path != null && path.startsWith("/greatreads")) {
                        target = failed.toString();
                    } else if (path != null && !path.isEmpty() && !path.equals("/")) {
                        try {
                            app.getAssets().open("web" + path).close();
                            target = failed.toString();
                        } catch (IOException notBundled) { /* Home fallback */ }
                    }
                }
                android.util.Log.i("EreaderOffline",
                    "main-frame load failed → bundled shell fallback: " + target);
                final String t = target;
                view.post(() -> view.loadUrl(t));
                return;
            }
            super.onReceivedError(view, request, error);
        }

        // Let resume/watchdog paths pin the next load to the bundled shell instead
        // of making the user wait out a TCP timeout to the missing host (#275).
        void forceOffline() { forcedOfflineReload = true; }

        // The main-frame URL currently loading, for the stall watchdog below.
        private volatile String pendingMainUrl = null;

        @Override
        public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
            super.onPageStarted(view, url, favicon);
            if (url == null || !url.contains(SHELL_HOST)) return;
            if (isBundledPage(url)) return;   // local once intercepted; cannot stall
            // A server-rendered page against an unreachable host does not fail fast —
            // it hangs on the connect timeout, which is what produced the black
            // screen (#270). If it hasn't painted in 6s, ask the network directly
            // and land on the offline Home rather than waiting it out (#275).
            final String started = url;
            pendingMainUrl = url;
            view.postDelayed(() -> {
                if (!started.equals(pendingMainUrl)) return;      // finished or superseded
                // #361: a slow load on a working network is NOT offline. Only
                // consider the stall when the OS itself reports no usable network;
                // a genuinely unreachable host surfaces via onReceivedError.
                if (serverUp) return;
                new Thread(() -> {
                    final boolean up = hostReachable();
                    view.post(() -> {
                        if (!started.equals(pendingMainUrl) || up) return;
                        android.util.Log.i("EreaderOffline",
                            "main-frame load stalled + host unreachable → offline home");
                        NativeDiag.note(app, "stalled", NativeDiag.d("url", started));
                        forcedOfflineReload = true;
                        pendingMainUrl = null;
                        view.loadUrl(HOME_URL);
                    });
                }).start();
            }, 6000);
        }

        @Override
        public void doUpdateVisitedHistory(WebView view, String url, boolean isReload) {
            super.doUpdateVisitedHistory(view, url, isReload);
            onMainUrlChanged(url);   // #426: reader hides the nav bar
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            // A page loaded successfully. If it came live (not a cached/bundled
            // copy), clear the forced-offline latch so navigation stays live. A
            // cached copy keeps the latch; the next main-frame request retries live
            // (see shouldInterceptRequest) and resume clears it when back online.
            if (!servedOfflineMain) forcedOfflineReload = false;
            pendingMainUrl = null;
            super.onPageFinished(view, url);

            // Whatever the device recorded while it was cut off goes out now.
            if (serverUp) new Thread(() -> NativeDiag.flush(app)).start();

            // Last-resort net for the black screen (#275): a "finished" load that
            // produced an EMPTY document renders as the WebView's black background
            // with no error and no page to report it. If that happens on a
            // server-rendered URL, land on the offline Home instead of a void.
            if (url == null || isBundledPage(url) || !url.contains(SHELL_HOST)) return;
            view.evaluateJavascript(
                "(function(){try{return document.body?document.body.childElementCount:0;}catch(e){return -1;}})()",
                v -> {
                    int kids;
                    try { kids = Integer.parseInt(String.valueOf(v).trim()); } catch (Exception e) { kids = -1; }
                    if (kids > 0) return;
                    // #361: a blank read while the network is fine (page still
                    // painting, quick navigation) must not dump us on offline Home.
                    if (serverUp) return;
                    if (servedOfflineMain) return;   // already the cached copy: don't loop
                    NativeDiag.note(app, "blank_page", NativeDiag.d("url", url, "children", kids));
                    android.util.Log.i("EreaderOffline", "blank document after load → offline home: " + url);
                    forcedOfflineReload = true;
                    view.loadUrl(HOME_URL);
                });
        }

        @Override
        public boolean onRenderProcessGone(WebView view, android.webkit.RenderProcessGoneDetail detail) {
            android.util.Log.e("Ereader", "WebView renderer gone (didCrash="
                + (detail != null && detail.didCrash()) + ") — rebuilding on Home (#211)");
            // #337: the in-place recovery hides this from the user, so say it happened.
            NativeDiag.note(app, "render_gone", NativeDiag.d(
                    "did_crash", detail != null && detail.didCrash(),
                    "priority_at_exit", detail != null ? detail.rendererPriorityAtExit() : -1,
                    "url", String.valueOf(view.getUrl())),
                "warning", "WebView renderer died", false);
            MainActivity.recoverFromRenderGone(view);
            return true;   // handled — do NOT let the OS kill the whole app
        }
    }

    // ---- Native launch diagnostics (#275) -----------------------------------
    // gr-diag.js can only report from a page that rendered — useless for the exact
    // failure we are chasing, where nothing renders and the WebView's black
    // background is all you see. So the shell keeps its own ring buffer on disk and
    // ships it to the server the next time a page loads online. This is the device
    // visibility the #270 post-mortem said we had to get before anything else.
    static class NativeDiag {
        private static final String PREFS = "ereader_diag";
        private static final String KEY = "queue";
        private static final int MAX = 40;

        static void note(android.content.Context app, String event, org.json.JSONObject detail) {
            note(app, event, detail, null, null, false);
        }

        // `sync` = commit() instead of apply(): the crash handler must have the
        // event on disk before the process dies, and apply() writes later.
        static synchronized void note(android.content.Context app, String event, org.json.JSONObject detail,
                                      String level, String title, boolean sync) {
            try {
                android.content.SharedPreferences p =
                    app.getSharedPreferences(PREFS, android.content.Context.MODE_PRIVATE);
                org.json.JSONArray q = new org.json.JSONArray(p.getString(KEY, "[]"));
                org.json.JSONObject o = new org.json.JSONObject();
                o.put("event", event);
                o.put("at", iso(System.currentTimeMillis()));
                if (level != null) o.put("level", level);
                if (title != null) o.put("title", title);
                org.json.JSONObject d = (detail != null) ? detail : new org.json.JSONObject();
                d.put("src", "native");
                o.put("detail", d);
                q.put(o);
                while (q.length() > MAX) q.remove(0);   // ring buffer: a long trip must not grow forever
                android.content.SharedPreferences.Editor e = p.edit().putString(KEY, q.toString());
                if (sync) e.commit(); else e.apply();
                android.util.Log.i("EreaderOffline", "diag " + event + " " + d);
            } catch (Exception ignored) {}
        }

        static String iso(long ms) {
            java.text.SimpleDateFormat f = new java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'",
                    java.util.Locale.US);
            f.setTimeZone(java.util.TimeZone.getTimeZone("UTC"));
            return f.format(new java.util.Date(ms));
        }

        // ---- Why did the process die? (#337) ----
        // Java crash: record the exception before the default handler kills us.
        // Idempotent, and chains to whatever handler was there (the OS dialog/kill).
        private static boolean sCrashHooked;
        static synchronized void installCrashHandler(android.content.Context ctx) {
            if (sCrashHooked) return;
            sCrashHooked = true;
            final android.content.Context app = ctx.getApplicationContext();
            final Thread.UncaughtExceptionHandler prev = Thread.getDefaultUncaughtExceptionHandler();
            Thread.setDefaultUncaughtExceptionHandler((t, ex) -> {
                try {
                    note(app, "crash", d("thread", t.getName(), "exception", clip(String.valueOf(ex), 300),
                            "stack", stackOf(ex)),
                         "error", "App crash: " + ex.getClass().getSimpleName(), true);
                } catch (Throwable ignored) {}
                if (prev != null) prev.uncaughtException(t, ex);
                else { android.os.Process.killProcess(android.os.Process.myPid()); System.exit(10); }
            });
        }

        // Top frames + the root cause, kept well under the server's 2000-char detail
        // cap (anything over it is replaced by {"truncated": true}).
        static String stackOf(Throwable ex) {
            StringBuilder sb = new StringBuilder();
            StackTraceElement[] st = ex.getStackTrace();
            for (int i = 0; i < st.length && i < 12; i++) sb.append("at ").append(st[i]).append('\n');
            Throwable root = ex;
            while (root.getCause() != null && root.getCause() != root) root = root.getCause();
            if (root != ex) {
                sb.append("root cause: ").append(root).append('\n');
                StackTraceElement[] rs = root.getStackTrace();
                for (int i = 0; i < rs.length && i < 6; i++) sb.append("at ").append(rs[i]).append('\n');
            }
            return clip(sb.toString(), 1300);
        }

        static String clip(String s, int n) {
            return (s == null || s.length() <= n) ? s : s.substring(0, n) + "…";
        }

        // Anything else (OS kill for memory, ANR, native crash, swipe-away) leaves no
        // handler call, but Android 11+ remembers it. On a cold launch, ship each exit
        // we haven't reported yet. This is also what tells a crash from a normal relaunch.
        private static final String EXIT_SEEN = "exit_seen_ts";
        static void noteProcessExits(android.content.Context ctx) {
            if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.R) return;
            try {
                android.content.Context app = ctx.getApplicationContext();
                android.content.SharedPreferences p =
                    app.getSharedPreferences(PREFS, android.content.Context.MODE_PRIVATE);
                long seen = p.getLong(EXIT_SEEN, 0L);
                android.app.ActivityManager am =
                    (android.app.ActivityManager) app.getSystemService(android.content.Context.ACTIVITY_SERVICE);
                java.util.List<android.app.ApplicationExitInfo> exits =
                    am.getHistoricalProcessExitReasons(app.getPackageName(), 0, 5);
                long newest = seen;
                // The list is newest first; report oldest first so /logs reads in order.
                for (int i = exits.size() - 1; i >= 0; i--) {
                    android.app.ApplicationExitInfo x = exits.get(i);
                    if (x.getTimestamp() <= seen) continue;
                    newest = Math.max(newest, x.getTimestamp());
                    String reason = exitReason(x.getReason());
                    boolean bad = x.getReason() == android.app.ApplicationExitInfo.REASON_CRASH
                            || x.getReason() == android.app.ApplicationExitInfo.REASON_CRASH_NATIVE
                            || x.getReason() == android.app.ApplicationExitInfo.REASON_ANR
                            || x.getReason() == android.app.ApplicationExitInfo.REASON_LOW_MEMORY
                            || x.getReason() == android.app.ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE
                            || x.getReason() == android.app.ApplicationExitInfo.REASON_INITIALIZATION_FAILURE;
                    String desc = x.getDescription();
                    note(app, "process_exit", d(
                            "reason", reason,
                            "description", desc == null ? "" : clip(desc, 300),
                            "importance", x.getImportance(),
                            "status", x.getStatus(),
                            "pss_kb", x.getPss(),
                            "rss_kb", x.getRss(),
                            "process", x.getProcessName(),
                            "exit_time", iso(x.getTimestamp())),
                         bad ? "error" : "info", "App exit: " + reason, false);
                }
                if (newest > seen) p.edit().putLong(EXIT_SEEN, newest).apply();
            } catch (Exception e) {
                android.util.Log.w("Ereader", "exit reasons unavailable", e);
            }
        }

        static String exitReason(int r) {
            switch (r) {
                case android.app.ApplicationExitInfo.REASON_EXIT_SELF: return "EXIT_SELF";
                case android.app.ApplicationExitInfo.REASON_SIGNALED: return "SIGNALED";
                case android.app.ApplicationExitInfo.REASON_LOW_MEMORY: return "LOW_MEMORY";
                case android.app.ApplicationExitInfo.REASON_CRASH: return "CRASH";
                case android.app.ApplicationExitInfo.REASON_CRASH_NATIVE: return "CRASH_NATIVE";
                case android.app.ApplicationExitInfo.REASON_ANR: return "ANR";
                case android.app.ApplicationExitInfo.REASON_INITIALIZATION_FAILURE: return "INITIALIZATION_FAILURE";
                case android.app.ApplicationExitInfo.REASON_PERMISSION_CHANGE: return "PERMISSION_CHANGE";
                case android.app.ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE: return "EXCESSIVE_RESOURCE_USAGE";
                case android.app.ApplicationExitInfo.REASON_USER_REQUESTED: return "USER_REQUESTED";
                case android.app.ApplicationExitInfo.REASON_USER_STOPPED: return "USER_STOPPED";
                case android.app.ApplicationExitInfo.REASON_DEPENDENCY_DIED: return "DEPENDENCY_DIED";
                case android.app.ApplicationExitInfo.REASON_OTHER: return "OTHER";
                default: return "UNKNOWN_" + r;
            }
        }

        static org.json.JSONObject d(Object... kv) {
            org.json.JSONObject o = new org.json.JSONObject();
            try {
                for (int i = 0; i + 1 < kv.length; i += 2) o.put(String.valueOf(kv[i]), kv[i + 1]);
            } catch (Exception ignored) {}
            return o;
        }

        // Ship everything queued, then clear. Background thread only.
        // Only the events actually shipped are removed, so anything noted while the
        // POST was in flight (e.g. #337 exit reasons at launch) waits for the next flush.
        static void flush(android.content.Context app) {
            String payload;
            int shipped;
            synchronized (NativeDiag.class) {
                String q = app.getSharedPreferences(PREFS, android.content.Context.MODE_PRIVATE)
                              .getString(KEY, "[]");
                if (q == null || "[]".equals(q) || q.isEmpty()) return;
                try { shipped = new org.json.JSONArray(q).length(); } catch (Exception e) { shipped = Integer.MAX_VALUE; }
                payload = "{\"events\":" + q + "}";
            }
            java.net.HttpURLConnection c = null;
            try {
                c = (java.net.HttpURLConnection) new java.net.URL(
                        "http://" + SHELL_HOST + ":8092/api/client-events").openConnection();
                c.setRequestMethod("POST");
                c.setRequestProperty("Content-Type", "application/json");
                c.setDoOutput(true);
                c.setConnectTimeout(3000);
                c.setReadTimeout(3000);
                c.getOutputStream().write(payload.getBytes("UTF-8"));
                int code = c.getResponseCode();
                if (code >= 200 && code < 300) {
                    synchronized (NativeDiag.class) {
                        android.content.SharedPreferences p =
                            app.getSharedPreferences(PREFS, android.content.Context.MODE_PRIVATE);
                        String rest = "[]";
                        try {
                            org.json.JSONArray now = new org.json.JSONArray(p.getString(KEY, "[]"));
                            org.json.JSONArray keep = new org.json.JSONArray();
                            for (int i = shipped; i < now.length(); i++) keep.put(now.get(i));
                            rest = keep.toString();
                        } catch (Exception ignored) {}
                        p.edit().putString(KEY, rest).apply();
                    }
                }
            } catch (Exception ignored) {
            } finally {
                if (c != null) try { c.disconnect(); } catch (Exception ignored) {}
            }
        }
    }

    // A bundled page keeps working with no host — never redirect away from one.
    private static boolean isBundledPage(String url) {
        return url.contains("reader.html") || url.contains("player.html");
    }

    // Is the actual host reachable? ConnectivityManager only knows the radio is up,
    // which is exactly wrong for the camping case (WiFi present, Tailscale host
    // gone) and for a laggy reconnect. Two quick tries so a single dropped packet
    // doesn't bounce the user out of a working page. Never call on the main thread.
    private static boolean hostReachable() {
        for (int i = 0; i < 2; i++) {
            java.net.HttpURLConnection c = null;
            try {
                c = (java.net.HttpURLConnection) new java.net.URL(HOME_URL).openConnection();
                c.setRequestMethod("HEAD");
                c.setConnectTimeout(2000);
                c.setReadTimeout(2000);
                if (c.getResponseCode() > 0) return true;
            } catch (Exception ignored) {
            } finally {
                if (c != null) try { c.disconnect(); } catch (Exception ignored) {}
            }
        }
        return false;
    }

    private static boolean isOnline(android.content.Context ctx) {
        try {
            ConnectivityManager cm = (ConnectivityManager) ctx.getSystemService(CONNECTIVITY_SERVICE);
            if (cm == null) return true;            // can't tell → assume online (load live)
            Network n = cm.getActiveNetwork();
            if (n == null) return false;
            NetworkCapabilities caps = cm.getNetworkCapabilities(n);
            return caps != null && caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET);
        } catch (Exception e) {
            return true;
        }
    }

    private static boolean isTextMime(String m) {
        return m != null && (m.startsWith("text/") || m.equals("application/javascript")
                || m.equals("application/json") || m.equals("image/svg+xml"));
    }

    private static String mimeFor(String path) {
        String p = path.toLowerCase();
        if (p.endsWith(".html") || p.endsWith(".htm")) return "text/html";
        if (p.endsWith(".js"))    return "application/javascript";
        if (p.endsWith(".css"))   return "text/css";
        if (p.endsWith(".json"))  return "application/json";
        if (p.endsWith(".svg"))   return "image/svg+xml";
        if (p.endsWith(".png"))   return "image/png";
        if (p.endsWith(".jpg") || p.endsWith(".jpeg")) return "image/jpeg";
        if (p.endsWith(".gif"))   return "image/gif";
        if (p.endsWith(".webp"))  return "image/webp";
        if (p.endsWith(".ico"))   return "image/x-icon";
        if (p.endsWith(".woff2")) return "font/woff2";
        if (p.endsWith(".woff"))  return "font/woff";
        if (p.endsWith(".ttf"))   return "font/ttf";
        if (p.endsWith(".otf"))   return "font/otf";
        if (p.endsWith(".eot"))   return "application/vnd.ms-fontobject";
        if (p.endsWith(".mp3"))   return "audio/mpeg";
        return "application/octet-stream";
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        // Don't slam the bars back to hidden if the web UI just asked for
        // them — that would defeat the whole point of showSystemBars().
        if (hasFocus && !systemBarsRequested) {
            applyImmersive();
        }
    }

    // #432: how long a gesture-revealed nav bar stays before the reader hides it.
    private static final long REHIDE_NAV_DELAY_MS = 1500;

    // Re-checks state at fire time: the reader may have closed, or the web UI
    // may have asked for the bars (keyboard / menu) in the meantime.
    private final Runnable rehideNavBar = () -> {
        if (sReaderOpen && !systemBarsRequested && hasWindowFocus()) applyImmersive();
    };

    // #443: remember the status bar height and hand it to the open page. It can
    // change while a page is up (fold / unfold), so push it as well as serving it.
    private void noteStatusInset(int px) {
        float css = px / getResources().getDisplayMetrics().density;
        if (css == sStatusInsetCss) return;
        sStatusInsetCss = css;
        if (webView != null) webView.evaluateJavascript(
            "document.documentElement.style.setProperty('--gr-inset-top','" + css + "px')", null);
    }

    // #443: dark icons on a light page, light icons on a dark one.
    private void applyStatusIcons() {
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.R) return;
        WindowInsetsController c = getWindow().getInsetsController();
        int f = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS;
        if (c != null) c.setSystemBarsAppearance(sDarkPage ? 0 : f, f);
    }

    private void applyImmersive() {
        // Status bar: shown, except inside a book (#443). Navigation bar
        // (gesture pill): visible, so Android system gestures (swipe-up home,
        // edge-swipe back) work without summoning it. Exception (#426): while a book is open
        // in reader.html the nav bar (the white gesture handle) is hidden too.
        // On API 31+ that uses BEHAVIOR_DEFAULT, under which gesture-nav
        // gestures (swipe-up home, edge back) still fire directly with the
        // bar hidden, so it's the handle that goes, not the function. API 30
        // falls back to transient bars (first swipe reveals, second acts).
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.R) {
            // Controller ONLY on API 30+. Mixing the deprecated
            // setSystemUiVisibility() flags here resets the controller's state
            // and lets the status bar slip back in (transparent but present).
            // Drops releaseImmersive()'s keyboard padding (the insets listener in onCreate).
            getWindow().getDecorView().requestApplyInsets();
            WindowInsetsController c = getWindow().getInsetsController();
            if (c != null) {
                // Status bar can still be pulled down transiently by a swipe.
                if (sReaderOpen && android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.S) {
                    c.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_DEFAULT);
                } else {
                    c.setSystemBarsBehavior(
                        WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                }
                if (sBookOpen) {
                    c.hide(WindowInsets.Type.statusBars());
                } else {
                    c.show(WindowInsets.Type.statusBars());
                }
                applyStatusIcons();
                if (sReaderOpen) {
                    c.hide(WindowInsets.Type.navigationBars());
                } else {
                    c.show(WindowInsets.Type.navigationBars());
                }
            }
        } else {
            // Legacy (< API 30): FLAG_FULLSCREEN + SYSTEM_UI_FLAG_FULLSCREEN
            // hide the status bar inside a book (#443); navigation stays visible
            // except in the reader (#426), where immersive-sticky hides it until
            // a swipe.
            int flags = View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN;
            if (sBookOpen) {
                getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
                flags |= View.SYSTEM_UI_FLAG_FULLSCREEN;
            } else {
                getWindow().clearFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
                if (!sDarkPage) flags |= View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
            }
            if (sReaderOpen) {
                flags |= View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                    | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                    | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY;
            }
            getWindow().getDecorView().setSystemUiVisibility(flags);
        }
    }

    private void releaseImmersive() {
        // Called while the web UI needs the soft keyboard (in-book search). The insets
        // listener pads the content by the keyboard's height while systemBarsRequested
        // (the search box stays above the keyboard), but we KEEP the status bar
        // hidden (this only runs inside a book) and keep the
        // nav pill visible. hideSystemBars()/applyImmersive() restores
        // edge-to-edge afterwards.
        if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.R) {
            getWindow().getDecorView().requestApplyInsets();
            WindowInsetsController c = getWindow().getInsetsController();
            if (c != null) {
                c.setSystemBarsBehavior(
                    WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                c.hide(WindowInsets.Type.statusBars());
                c.show(WindowInsets.Type.navigationBars());
            }
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
            );
        }
    }

    // Wrap a WebView-supplied ActionMode.Callback so that the floating
    // text-selection toolbar never actually appears, while the underlying
    // ActionMode is still created and destroyed normally so Chromium's
    // selection state machine stays healthy.
    private static ActionMode.Callback wrapEmptyMenu(final ActionMode.Callback inner) {
        return new ActionMode.Callback() {
            @Override
            public boolean onCreateActionMode(ActionMode mode, Menu menu) {
                // Let Chromium populate, then clear and hide immediately.
                boolean r = inner != null && inner.onCreateActionMode(mode, menu);
                if (menu != null) menu.clear();
                try { mode.hide(Long.MAX_VALUE); } catch (Throwable ignored) {}
                return r;
            }
            @Override
            public boolean onPrepareActionMode(ActionMode mode, Menu menu) {
                if (inner != null) inner.onPrepareActionMode(mode, menu);
                if (menu != null) menu.clear();
                try { mode.hide(Long.MAX_VALUE); } catch (Throwable ignored) {}
                return true;
            }
            @Override
            public boolean onActionItemClicked(ActionMode mode, MenuItem item) {
                return false;
            }
            @Override
            public void onDestroyActionMode(ActionMode mode) {
                if (inner != null) inner.onDestroyActionMode(mode);
            }
        };
    }

    /** JS bridge surface exposed to the WebView as `window.Android`.
     * Static (#210): it lives on the retained WebView and outlives any single
     * activity — window-bound operations (bars, wake lock, brightness) target
     * the CURRENT activity via cur(); service intents + file sharing use the
     * application context. */
    private static class JsBridge {
        private final android.content.Context app;
        private final android.os.Handler main =
            new android.os.Handler(android.os.Looper.getMainLooper());
        JsBridge(android.content.Context app) { this.app = app; }

        @JavascriptInterface
        public void showSystemBars() {
            systemBarsRequested = true;
            main.post(() -> { MainActivity a = cur(); if (a != null) a.releaseImmersive(); });
        }
        @JavascriptInterface
        public void hideSystemBars() {
            systemBarsRequested = false;
            main.post(() -> { MainActivity a = cur(); if (a != null) a.applyImmersive(); });
        }
        // #443: status bar height in CSS px, read by base.html before first paint.
        @JavascriptInterface
        public float statusBarInset() { return sStatusInsetCss; }
        // #443: the page's theme, so the clock and icons stay readable on it.
        @JavascriptInterface
        public void setDarkPage(final boolean dark) {
            sDarkPage = dark;
            main.post(() -> {
                MainActivity a = cur();
                if (a != null && !systemBarsRequested) a.applyImmersive();
            });
        }
        // Keep the screen on while reading. Honours the "Keep screen awake"
        // toggle in Settings. Sets/clears FLAG_KEEP_SCREEN_ON on the
        // activity window, which is the canonical way to inhibit the OS
        // display timeout (the Web Wake Lock API silently no-ops in many
        // Android WebView configurations, so this is the reliable path).
        // The wanted state is remembered so a recreated activity (#210 fold)
        // re-applies it to its fresh window.
        @JavascriptInterface
        public void keepScreenOn(final boolean on) {
            keepScreenOnWanted = on;
            main.post(() -> {
                MainActivity a = cur(); if (a == null) return;
                if (on) {
                    a.getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
                } else {
                    a.getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
                }
            });
        }
        // Screen-as-light "reading lamp" (#40): set the activity window brightness
        // (0.0–1.0). Pass -1 (BRIGHTNESS_OVERRIDE_NONE) to restore the system
        // default. Window-level brightness needs no WRITE_SETTINGS permission and
        // only applies while this app is foreground — exactly like a lamp app.
        @JavascriptInterface
        public void setBrightness(final float level) {
            brightnessWanted = level;
            main.post(() -> {
                MainActivity a = cur(); if (a == null) return;
                WindowManager.LayoutParams lp = a.getWindow().getAttributes();
                lp.screenBrightness = level;
                a.getWindow().setAttributes(lp);
            });
        }
        // ---- Background audiobook playback + media controls ----
        // The player (player.js) calls these to drive the foreground
        // PlaybackService that keeps audio alive when the screen locks and
        // owns the MediaSession hardware/headphone buttons talk to.
        // mediaStart: begin/refresh the session with this book's metadata.
        @JavascriptInterface
        public void mediaStart(String title, String artist, String coverUrl) {
            Intent i = new Intent(app, PlaybackService.class)
                    .setAction(PlaybackService.ACTION_START);
            i.putExtra("title", title);
            i.putExtra("artist", artist);
            i.putExtra("coverUrl", coverUrl);
            i.putExtra("playing", true);
            startMediaService(app, i);
        }
        // mediaState: push the current play/pause state + book-global position
        // (seconds), total duration (seconds) and playback rate. While the
        // service is already running we update it in-process (no background FGS
        // start, which Android 12+ blocks once the screen is locked).
        @JavascriptInterface
        public void mediaState(final boolean playing, final double position,
                               final double duration, final double rate) {
            main.post(() -> {
                if (PlaybackService.isRunning()) {
                    PlaybackService.applyState(playing, position, duration, rate);
                    return;
                }
                Intent i = new Intent(app, PlaybackService.class)
                        .setAction(PlaybackService.ACTION_UPDATE);
                i.putExtra("playing", playing);
                i.putExtra("position", position);
                i.putExtra("duration", duration);
                i.putExtra("rate", rate);
                startMediaService(app, i);
            });
        }
        // mediaStop: tear down the session + notification (player closed).
        @JavascriptInterface
        public void mediaStop() {
            main.post(() -> {
                if (PlaybackService.isRunning()) { PlaybackService.stopFromBridge(); return; }
                Intent i = new Intent(app, PlaybackService.class)
                        .setAction(PlaybackService.ACTION_STOP);
                startMediaService(app, i);
            });
        }
        // Share a PNG image generated client-side (canvas → base64). The
        // Web Share API requires a secure context, but our WebView loads
        // over plain HTTP from Tailscale, so we cannot rely on
        // navigator.share({files}). Instead the JS encodes the canvas to
        // base64 and hands it here; we drop it in cacheDir/share, wrap a
        // FileProvider content:// URI around it, and fire ACTION_SEND. The
        // system chooser includes "Save to Photos", every messaging app,
        // Drive, etc.
        // ---- In-app updater (#277) ------------------------------------------
        // Installing a new build used to be: type a URL, download, confirm, find
        // the file, tap it, confirm. Everything except Android's own install
        // confirmation can be done from here.

        /** The running build's versionName, so the page can compare against the server. */
        @JavascriptInterface
        public String appVersion() {
            try {
                return app.getPackageManager().getPackageInfo(app.getPackageName(), 0).versionName;
            } catch (Exception e) {
                return "";
            }
        }

        /**
         * The build stamp baked into THIS APK's assets (#277). versionName only moves
         * on a commit, while the APK is rebuilt many times in between — comparing
         * semver alone reports "up to date" for a build that is hours older than the
         * one on the server. This is the comparable value.
         */
        @JavascriptInterface
        public String appBuildStamp() {
            try (java.io.InputStream in = app.getAssets().open("web/build-stamp.txt")) {
                java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
                byte[] buf = new byte[256];
                int n;
                while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
                return out.toString("UTF-8").trim();
            } catch (Exception e) {
                return "";      // pre-#277 build → caller falls back to version compare
            }
        }

        /** Has the user allowed us to install packages? (Always true below API 26.) */
        @JavascriptInterface
        public boolean canInstallPackages() {
            try {
                if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) return true;
                return app.getPackageManager().canRequestPackageInstalls();
            } catch (Exception e) {
                return false;
            }
        }

        /** Send the user to the one-time "install unknown apps" toggle for this app. */
        @JavascriptInterface
        public void requestInstallPermission() {
            main.post(() -> {
                try {
                    Intent i = new Intent(android.provider.Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + app.getPackageName()));
                    i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    app.startActivity(i);
                } catch (Exception e) {
                    android.util.Log.e("Ereader", "requestInstallPermission failed", e);
                }
            });
        }

        /**
         * Download the staged APK, verify it against the server's sha256, and hand it
         * to the package installer. Progress is reported back to the page through
         * window.grUpdateProgress(state, pct, message).
         */
        @JavascriptInterface
        public void updateApp(final String url, final String expectedSha) {
            new Thread(() -> {
                java.net.HttpURLConnection c = null;
                try {
                    progress("downloading", 0, "Starting download\u2026");
                    java.io.File dir = new java.io.File(app.getCacheDir(), "updates");
                    if (!dir.exists()) dir.mkdirs();
                    java.io.File out = new java.io.File(dir, "ereader.apk");

                    c = (java.net.HttpURLConnection) new java.net.URL(url).openConnection();
                    c.setConnectTimeout(10000);
                    c.setReadTimeout(30000);
                    int code = c.getResponseCode();
                    if (code < 200 || code >= 300) throw new java.io.IOException("HTTP " + code);
                    int total = c.getContentLength();

                    java.security.MessageDigest md = java.security.MessageDigest.getInstance("SHA-256");
                    java.io.InputStream in = c.getInputStream();
                    java.io.FileOutputStream fos = new java.io.FileOutputStream(out);
                    try {
                        byte[] buf = new byte[64 * 1024];
                        long got = 0;
                        int lastPct = -1, n;
                        while ((n = in.read(buf)) > 0) {
                            fos.write(buf, 0, n);
                            md.update(buf, 0, n);
                            got += n;
                            int pct = (total > 0) ? (int) (got * 100 / total) : 0;
                            if (pct != lastPct) {           // don't spam the WebView
                                lastPct = pct;
                                progress("downloading", pct, (got / 1048576) + " of " + (total / 1048576) + " MB");
                            }
                        }
                    } finally {
                        try { fos.close(); } catch (Exception ignored) {}
                        try { in.close(); } catch (Exception ignored) {}
                    }

                    // A truncated download over a flaky Tailscale link must fail here,
                    // not become a corrupt install.
                    StringBuilder sb = new StringBuilder();
                    for (byte b : md.digest()) sb.append(String.format("%02x", b));
                    String got = sb.toString();
                    if (expectedSha != null && !expectedSha.isEmpty()
                            && !expectedSha.equalsIgnoreCase(got)) {
                        out.delete();
                        progress("error", 0, "Download corrupted (checksum mismatch) \u2014 not installed");
                        NativeDiag.note(app, "app_update", NativeDiag.d("result", "sha_mismatch"));
                        return;
                    }

                    if (!canInstallPackages()) {
                        progress("permission", 100, "Allow installing apps from GreatReads, then tap Update again");
                        requestInstallPermission();
                        return;
                    }

                    NativeDiag.note(app, "app_update", NativeDiag.d("result", "installer_opened", "bytes", out.length()));
                    progress("installing", 100, "Opening installer\u2026");
                    android.net.Uri uri = androidx.core.content.FileProvider.getUriForFile(
                        app, app.getPackageName() + ".fileprovider", out);
                    Intent i = new Intent(Intent.ACTION_VIEW);
                    i.setDataAndType(uri, "application/vnd.android.package-archive");
                    i.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                    app.startActivity(i);
                } catch (Exception e) {
                    android.util.Log.e("Ereader", "updateApp failed", e);
                    progress("error", 0, String.valueOf(e.getMessage()));
                    NativeDiag.note(app, "app_update", NativeDiag.d("result", "error", "msg", String.valueOf(e.getMessage())));
                } finally {
                    if (c != null) try { c.disconnect(); } catch (Exception ignored) {}
                }
            }).start();
        }

        private void progress(final String state, final int pct, final String msg) {
            main.post(() -> {
                WebView wv = sWebView;
                if (wv == null) return;
                String js = "window.grUpdateProgress && window.grUpdateProgress("
                    + org.json.JSONObject.quote(state) + "," + pct + ","
                    + org.json.JSONObject.quote(msg == null ? "" : msg) + ")";
                try { wv.evaluateJavascript(js, null); } catch (Exception ignored) {}
            });
        }

        @JavascriptInterface
        public void shareImage(final String base64Png, final String chooserTitle) {
            main.post(() -> {
                try {
                    byte[] bytes = android.util.Base64.decode(base64Png, android.util.Base64.DEFAULT);
                    java.io.File dir = new java.io.File(app.getCacheDir(), "share");
                    if (!dir.exists()) dir.mkdirs();
                    java.io.File outFile = new java.io.File(dir,
                        "greatreads-quote-" + System.currentTimeMillis() + ".png");
                    java.io.FileOutputStream fos = new java.io.FileOutputStream(outFile);
                    try { fos.write(bytes); } finally { fos.close(); }
                    android.net.Uri uri = androidx.core.content.FileProvider.getUriForFile(
                        app, app.getPackageName() + ".fileprovider", outFile);
                    Intent send = new Intent(Intent.ACTION_SEND);
                    send.setType("image/png");
                    send.putExtra(Intent.EXTRA_STREAM, uri);
                    send.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                    Intent chooser = Intent.createChooser(send,
                        chooserTitle != null && !chooserTitle.isEmpty() ? chooserTitle : "Share quote");
                    chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    app.startActivity(chooser);
                } catch (Exception e) {
                    android.util.Log.e("Ereader", "shareImage failed", e);
                }
            });
        }

    }

    @Override
    public void onBackPressed() {
        // #208: on a book page (reader/player), back ALWAYS goes Home — never
        // exits the app, never walks WebView history. (History tricks don't
        // work anyway: Chromium skips history entries added without a user
        // gesture, so canGoBack() lies on a cold-rehydrated page, and exiting
        // just rehydrated straight back into the book — an exit trap.)
        // The page gets first crack via window.grHandleBack() so an OPEN
        // overlay (dictionary/wiki/ebook-on-player) closes instead; any other
        // result — false, error, no hook — lands on Home. NOT "/": the root
        // bootstrap would bounce right back into the book.
        String u = webView.getUrl();
        if (u != null && (u.contains("reader.html") || u.contains("player.html"))) {
            // Watchdog (#211): grHandleBack needs the page's JS to be ALIVE. A
            // wedged/dead page never answers — back must go Home regardless, so
            // if no verdict lands within 300ms we navigate anyway.
            final boolean[] settled = { false };
            final Runnable goHome = () -> {
                if (settled[0]) return;
                settled[0] = true;
                webView.loadUrl(HOME_URL);
            };
            webView.postDelayed(goHome, 300);
            webView.evaluateJavascript(
                "(function(){try{return !!(window.grHandleBack&&window.grHandleBack());}catch(e){return false;}})()",
                v -> {
                    if ("true".equals(v)) settled[0] = true;   // overlay closed — handled
                    else goHome.run();
                });
            return;
        }
        if (webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        // #240: re-assert brightness / keep-awake on every resume — covers fold
        // paths that stop→resume the activity without a full recreate, so the
        // physical-session screen brightness never drops back to system default.
        applyWindowPowerState();
        // #275: the retained WebView (#210) means resuming does NOT re-run the load,
        // so coming back after losing signal leaves a server page that is stale, blank,
        // or about to fail. Check the host and land on the offline Home if it's gone.
        // #370: re-probe the SERVER first (off-thread), then decide.
        probeServerAsync(() -> {
            final WebView w = webView;
            if (w != null) w.post(this::maybeLandOfflineOnResume);
        });
    }

    // ---- #370: server reachability (NOT Android connectivity) -------------------
    // isOnline() is true on Wi-Fi/LTE with Tailscale off, which made every request
    // wait out a connect timeout before the cache was used. This probe is the one
    // offline signal for the whole shell.
    static volatile boolean serverUp = true;
    private static final Object PROBE_LOCK = new Object();
    private static java.util.concurrent.ScheduledExecutorService sProbeExec;
    private static boolean sProbeStarted = false;

    // Blocking probe; any HTTP answer (even 404/500) means the server is up.
    private static boolean probeServerOnce() {
        java.net.HttpURLConnection c = null;
        try {
            c = (java.net.HttpURLConnection) new java.net.URL("http://" + SHELL_HOST + ":" + SHELL_PORT + "/").openConnection();
            c.setRequestMethod("GET");
            c.setInstanceFollowRedirects(false);
            c.setUseCaches(false);
            c.setConnectTimeout(3000);
            c.setReadTimeout(3000);
            return c.getResponseCode() > 0;
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) try { c.disconnect(); } catch (Exception ignored) {}
        }
    }

    // Probe, publish the result, and on a down→up flip reload a cached main page live.
    // Down only after PROBE_FAILS_TO_DOWN consecutive failures; up at once on any success.
    private static final int PROBE_FAILS_TO_DOWN = 2;
    private static int sProbeFails = 0;   // guarded by PROBE_LOCK

    // Returns true if the probe succeeded.
    private static boolean runProbe(android.content.Context ctx) {
        boolean up = probeServerOnce();
        if (up) {
            setServerUp(ctx, "probe");
        } else {
            boolean flipped = false;
            int fails;
            synchronized (PROBE_LOCK) {
                fails = ++sProbeFails;
                if (fails >= PROBE_FAILS_TO_DOWN && serverUp) {
                    serverUp = false;
                    flipped = true;
                }
            }
            if (flipped) NativeDiag.note(ctx, "server_down", NativeDiag.d("fails", fails, "via", "probe"));
            rescheduleProbe();
        }
        return up;
    }

    // Immediate up: any successful probe, liveFetch, or HTTP answer from the host.
    static void setServerUp(android.content.Context ctx, String via) {
        boolean was;
        synchronized (PROBE_LOCK) {
            sProbeFails = 0;
            was = serverUp;
            serverUp = true;
        }
        if (!was) {
            NativeDiag.note(ctx, "server_up", NativeDiag.d("via", via));
            goLiveIfShowingOfflineCopy(ctx);
            rescheduleProbe();
        }
    }

    // Immediate down: a real main-frame load failure.
    static void markServerDownNow(android.content.Context ctx) {
        boolean flipped = false;
        int fails;
        synchronized (PROBE_LOCK) {
            fails = Math.max(++sProbeFails, PROBE_FAILS_TO_DOWN);
            sProbeFails = fails;
            if (serverUp) { serverUp = false; flipped = true; }
        }
        if (flipped) NativeDiag.note(ctx, "server_down", NativeDiag.d("fails", fails, "via", "main_frame_error"));
        rescheduleProbe();
    }

    private static void goLiveIfShowingOfflineCopy(android.content.Context ctx) {
        final MainActivity a = cur();
        final WebView wv = sWebView;
        if (wv == null || sClient == null) return;
        wv.post(() -> {
            String u = wv.getUrl();
            if (u == null || !u.contains(SHELL_HOST)) return;
            // Never yank the user out of a bundled reader/player they're using;
            // they keep working and outbox flushing is done by the page itself.
            if (isBundledPage(u)) return;
            if (sClient.isShowingOfflineCopy()) {
                NativeDiag.note(ctx, "server_back_reload", NativeDiag.d("url", u));
                sClient.clearForce();
                wv.reload();
            }
        });
    }

    private void probeServerAsync(final Runnable after) {
        final android.content.Context ctx = getApplicationContext();
        new Thread(() -> {
            runProbe(ctx);
            if (after != null) after.run();
        }).start();
    }

    // Start-once: every 15s while up and clean, every 5s while down or after a
    // failed probe (so a blip is confirmed or cleared quickly), plus on any network change.
    private static android.content.Context sProbeCtx;
    private static java.util.concurrent.ScheduledFuture<?> sProbeNext;

    private static long probeDelaySec() {
        synchronized (PROBE_LOCK) { return (!serverUp || sProbeFails > 0) ? 5 : 15; }
    }

    private static void rescheduleProbe() {
        final java.util.concurrent.ScheduledExecutorService ex = sProbeExec;
        if (ex == null) return;
        synchronized (PROBE_LOCK) {
            if (sProbeNext != null) sProbeNext.cancel(false);
            sProbeNext = ex.schedule(() -> {
                try { runProbe(sProbeCtx); } catch (Exception ignored) {}
                rescheduleProbe();
            }, probeDelaySec(), java.util.concurrent.TimeUnit.SECONDS);
        }
    }

    private static void startProbing(final android.content.Context appCtx) {
        synchronized (PROBE_LOCK) {
            if (sProbeStarted) return;
            sProbeStarted = true;
        }
        sProbeCtx = appCtx;
        sProbeExec = java.util.concurrent.Executors.newSingleThreadScheduledExecutor();
        rescheduleProbe();
        try {
            ConnectivityManager cm = (ConnectivityManager) appCtx.getSystemService(CONNECTIVITY_SERVICE);
            if (cm != null) {
                cm.registerDefaultNetworkCallback(new ConnectivityManager.NetworkCallback() {
                    private void kick() {
                        sProbeExec.execute(() -> { try { runProbe(appCtx); } catch (Exception ignored) {} rescheduleProbe(); });
                    }
                    @Override public void onAvailable(Network n) { kick(); }
                    @Override public void onLost(Network n) { kick(); }
                    @Override public void onCapabilitiesChanged(Network n, NetworkCapabilities c) { kick(); }
                });
            }
        } catch (Exception e) {
            android.util.Log.w("EreaderOffline", "network callback unavailable: " + e);
        }
    }

    // Probe off the main thread; only redirect a server-rendered page, never a
    // bundled one the user is actively reading in. The offline Home returns to the
    // real Home by itself once the host answers again.
    private void maybeLandOfflineOnResume() {
        final WebView wv = webView;
        if (wv == null) return;
        final String u = wv.getUrl();
        if (u == null || !u.contains(SHELL_HOST) || isBundledPage(u)) return;
        if (serverUp) {
            // Back online while showing a cached copy (#361): drop the latch and
            // reload the same URL live so the session doesn't stay pinned offline.
            if (sClient != null && sClient.isShowingOfflineCopy()) {
                NativeDiag.note(getApplicationContext(), "resume_go_live", NativeDiag.d("url", u));
                sClient.clearForce();
                wv.reload();
            }
            return;
        }
        // Truly offline: if the host is gone and we're not already on a cached
        // copy, land on the cached Home (served by the client's cache).
        if (sClient != null && sClient.isShowingOfflineCopy()) return;
        new Thread(() -> {
            if (hostReachable()) return;
            wv.post(() -> {
                android.util.Log.i("EreaderOffline", "resume with host unreachable → cached home");
                NativeDiag.note(getApplicationContext(), "resume_offline", NativeDiag.d("url", u));
                if (sClient != null) sClient.forceOffline();
                wv.loadUrl(HOME_URL);
            });
        }).start();
    }

    // #482: started and not stopped. An update must never land while he's looking.
    static volatile boolean sOnScreen = false;
    private static volatile long sLeftAt = 0;
    private static final long BOOK_AWAY_MS = 30 * 60 * 1000L;

    @Override
    protected void onStart() {
        super.onStart();
        sOnScreen = true;
        AutoUpdater.schedulePeriodic(getApplicationContext());
    }

    @Override
    protected void onStop() {
        super.onStop();
        // During a fold the new activity can start before the old one stops.
        if (cur() == this) {
            sLeftAt = android.os.SystemClock.elapsedRealtime();
            sOnScreen = false;
            AutoUpdater.scheduleSoon(getApplicationContext());
        }
    }

    /**
     * #482: may the process be replaced now? False on screen, while an audiobook is in use,
     * for half an hour after leaving an open book (a glance away is still reading), or when the
     * page holds something a restart would lose (the physical reading timer, typed text).
     * Blocking; call off the main thread. No answer from the page counts as no.
     */
    static boolean canRestartForUpdate() {
        if (sOnScreen || PlaybackService.inUse()) return false;
        final WebView wv = sWebView;
        if (wv != null && sBookOpen
                && android.os.SystemClock.elapsedRealtime() - sLeftAt < BOOK_AWAY_MS) return false;
        if (wv != null) {
            final java.util.concurrent.CountDownLatch answered = new java.util.concurrent.CountDownLatch(1);
            final boolean[] free = { false };
            // Not wv.post: a detached view only queues it until it is attached again.
            new android.os.Handler(android.os.Looper.getMainLooper()).post(() ->
                wv.evaluateJavascript("!!(window.grUpdateBusy && window.grUpdateBusy())", v -> {
                free[0] = "false".equals(v);
                answered.countDown();
            }));
            try {
                if (!answered.await(3, java.util.concurrent.TimeUnit.SECONDS) || !free[0]) return false;
            } catch (InterruptedException e) {
                return false;
            }
        }
        return !sOnScreen && !PlaybackService.inUse();
    }

    @Override
    protected void onDestroy() {
        if (sRef != null && sRef.get() == this) sRef = null;
        super.onDestroy();
    }

    // #240: (re)apply the page-driven window POWER state — FLAG_KEEP_SCREEN_ON and
    // the physical-session screen brightness — to THIS activity's window. A fold
    // can tear down + recreate the activity (a physical display switch) with a
    // fresh window at default brightness; without a prompt re-apply the screen
    // visibly flashes to system/auto brightness and back. Idempotent; safe to call
    // from onCreate (pre-attach), onResume, and onConfigurationChanged.
    private void applyWindowPowerState() {
        if (keepScreenOnWanted) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        }
        if (brightnessWanted >= 0f) {
            WindowManager.LayoutParams blp = getWindow().getAttributes();
            blp.screenBrightness = brightnessWanted;
            getWindow().setAttributes(blp);
        }
    }

    // Foldable posture changes (fold <-> unfold) fire onConfigurationChanged
    // instead of recreating the Activity because the manifest declares
    // android:configChanges. We just need to re-apply the immersive UI flags
    // so the system bars don't pop back in after the new layout pass.
    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        super.onConfigurationChanged(newConfig);
        applyWindowPowerState();   // #240: a posture change must not drop brightness/keep-awake
        if (systemBarsRequested) {
            releaseImmersive();
        } else {
            applyImmersive();
        }
    }
}
