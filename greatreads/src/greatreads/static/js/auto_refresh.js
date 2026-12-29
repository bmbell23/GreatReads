// #482: a page left open updates itself. The app and HomeForge both keep one page
// alive for days, so nothing reloaded it after a deploy. Each page carries the build
// that rendered it (window.GR_PAGE_BUILD); when the server reports another one, reload.
(function () {
    const POLL_MS = 60000;        // while the page stays open
    const IDLE_MS = 60000;        // never under someone's finger
    const RETRY_MS = 4000;        // just back: Wi-Fi / Tailscale may still be waking up
    const TRIED = 'gr.autoRefresh.tried';

    let lastTouch = Date.now();
    const EDIT_MS = 30 * 60000;   // half-typed text is kept this long, then it's forgotten text
    let editedAt = 0;
    let checking = false;

    ['pointerdown', 'keydown', 'wheel', 'scroll'].forEach(t =>
        window.addEventListener(t, () => { lastTouch = Date.now(); }, { passive: true, capture: true }));
    document.addEventListener('input', e => { if (e.isTrusted) editedAt = Date.now(); }, true);

    // _sess (app.js) is the physical reading timer; it lives only in this page.
    function inSession() { return typeof _sess !== 'undefined' && !!_sess; }

    // The Android app asks this before it installs an update over a hidden page.
    window.grUpdateBusy = function () { return inSession() || Date.now() - editedAt < EDIT_MS; };

    function busy() {
        if (window.grUpdateBusy()) return true;
        if (document.querySelector('.modal.show, .offcanvas.show')) return true;
        const a = document.activeElement;
        if (a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName))) return true;
        return Date.now() - lastTouch < IDLE_MS;
    }

    async function check() {
        if (checking || document.hidden || !window.GR_PAGE_BUILD || busy()) return true;
        checking = true;
        try {
            const r = await fetch((window.APP_BASE_PATH || '') + '/api/build-time', { cache: 'no-store' });
            if (!r.ok) return false;
            const built = (await r.json()).built;
            if (!built || built === window.GR_PAGE_BUILD) return true;
            if (document.hidden || busy()) return true;      // touched while we were asking
            // Once per build: a cached copy of the old page must not reload forever.
            if (sessionStorage.getItem(TRIED) === built) return true;
            sessionStorage.setItem(TRIED, built);
            location.reload();
            return true;
        } catch (_) {
            return false;                                    // offline: the next poll asks again
        } finally {
            checking = false;
        }
    }

    document.addEventListener('visibilitychange', async () => {
        if (document.hidden) return;
        lastTouch = 0;                                       // just back: nothing is under a finger yet
        if (!(await check())) setTimeout(check, RETRY_MS);
    });
    setInterval(check, POLL_MS);
})();
