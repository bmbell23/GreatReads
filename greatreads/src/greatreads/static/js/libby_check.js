/* Check Libby + Libby details/borrow popup — shared across pages (#205).
 *
 * Extracted from books.html so the shared cover-tap popup's "Check Libby" works
 * IN PLACE on every page (Library, Home, TBR, Journal, series/author strips)
 * instead of redirecting to the Store. Everything here is page-agnostic: it
 * talks to /api/libby/* and renders through GreatReads.openBookActions.
 * Store-page-only hooks (search-shelf re-render, the Libby settings modal, the
 * Newly-Imported badge) are typeof-guarded.
 *
 * Loads after app.js (needs GreatReads.apiCall / openBookActions / showToast).
 */

// Shared helpers (the Store page declares its own identical copies later, which
// harmlessly override these on that page).
if (typeof window.esc !== 'function')
    window.esc = s => (s || '').replace(/[&<>"]/g, m => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[m]));
if (typeof window.dispTitle !== 'function')
    window.dispTitle = t => (t && String(t).trim()) ? t : 'Untitled';

// The engine appends a `libraries` entry per matching seed query, so the same
// library repeats. Collapse to one row per library, keeping the best availability
// (available first, then shortest wait).
function libbyDedupeLibraries(libs) {
    const byKey = new Map();
    for (const l of (libs || [])) {
        const k = l.key || l.cardId;
        const cur = byKey.get(k);
        const better = !cur
            || (l.isAvailable && !cur.isAvailable)
            || (!cur.isAvailable && !l.isAvailable && (l.estimatedWaitDays || 9999) < (cur.estimatedWaitDays || 9999));
        if (better) byKey.set(k, l);
    }
    return [...byKey.values()];
}

// Map an engine search row → a Books card shape (kind:'libby'). A UNIFIED row (#197)
// carries `formats:{ebook,audiobook}` (each with its own OverDrive titleId + per-format
// availability/libraries); a single-media row is flat (backward compatible).
function _libbyFmt(f) {
    return f ? {
        titleId: String(f.titleId),
        isAvailable: !!f.isAvailable,
        onHold: !!f.onHold,
        holdsCount: f.holdsCount,
        estimatedWaitDays: f.estimatedWaitDays,
        libraries: libbyDedupeLibraries(f.libraries),
    } : null;
}
function libbyRowToCard(row) {
    const rf = row.formats || null;
    let formats, complete;
    if (rf) {
        // Unified search knows BOTH formats' status (present or definitively absent).
        formats = { ebook: _libbyFmt(rf.ebook), audiobook: _libbyFmt(rf.audiobook) };
        complete = true;
    } else {
        // Single-media row (series strip = ebook, or a media=X search): only ONE format
        // is known — don't imply anything about the other.
        const media = row.type || 'ebook';
        formats = { ebook: null, audiobook: null };
        formats[media] = _libbyFmt({
            titleId: row.id, isAvailable: row.isAvailable, onHold: row.onHold,
            holdsCount: row.holdsCount, estimatedWaitDays: row.estimatedWaitDays, libraries: row.libraries,
        });
        complete = false;
    }
    const eb = formats.ebook, ab = formats.audiobook;
    const primary = eb || ab;   // for the title_id used by details/cover/series lookups
    return {
        kind: 'libby',
        title_id: String((primary && primary.titleId) || row.id),
        formats,
        formatsComplete: complete,
        mediaType: row.type || (eb ? 'ebook' : ab ? 'audiobook' : 'ebook'),
        title: row.title,
        author: row.author,
        series: row.series || '',
        series_number: (row.seriesIndex !== '' && row.seriesIndex != null) ? row.seriesIndex : null,
        cover_url: row.cover || '',
        status: 'unowned',
        isAvailable: !!row.isAvailable,
        onHold: !!row.onHold,
        inLibrary: !!row.inLibrary,
        holdsCount: row.holdsCount != null ? row.holdsCount : (primary && primary.holdsCount),
        estimatedWaitDays: row.estimatedWaitDays != null ? row.estimatedWaitDays : (primary && primary.estimatedWaitDays),
        // Backward-compat top-level libraries (single-media rows / series items); unified
        // borrow uses the per-format libraries instead.
        libraries: libbyDedupeLibraries(row.libraries || (primary && primary.libraries) || []),
        _row: row,
    };
}

// Check Libby (#154): from a Wishlist/New/Upcoming book popup, search Libby for this
// title+author, pick the best match, and open the existing Borrow/Hold panel. Wired
// into the shared popup via grOpenBookActions (app.js) for non-owned books.
function grPickLibbyMatch(rows, title) {
    if (!rows || !rows.length) return null;
    const norm = s => (s || '').toLowerCase().replace(/[^a-z0-9 ]/g, ' ').split(/\s+/).filter(Boolean);
    const want = new Set(norm(title));
    if (!want.size) return rows[0];
    let best = null, bestScore = 0;
    for (const row of rows) {
        const got = new Set(norm(row.title));
        let overlap = 0; want.forEach(w => { if (got.has(w)) overlap++; });
        const score = overlap / want.size;
        if (score > bestScore) { bestScore = score; best = row; }
    }
    return bestScore >= 0.6 ? best : null;   // guard against a wrong-title top hit
}

async function grCheckLibby(titleEnc, authorEnc) {
    const title = decodeURIComponent(titleEnc || ''), author = decodeURIComponent(authorEnc || '');
    if (!title) return;
    GreatReads.showToast('Searching Libby…', 'info');
    let r;
    try {
        r = await GreatReads.apiCall(`/libby/search?q=${encodeURIComponent((title + ' ' + author).trim())}&library=all&page=1&per_page=10`);
    } catch (e) { GreatReads.showToast('Libby search failed', 'danger'); return; }
    const rows = (r && Array.isArray(r.results)) ? r.results : [];
    const match = grPickLibbyMatch(rows, title);
    if (!match) { GreatReads.showToast('No Libby match found for this title.', 'warning'); return; }
    const card = libbyRowToCard(match);
    // #333: keep the DB book's series (the popup this was opened from) so the Libby
    // popup can fall back to it when the engine's ebook-only series lookup is empty.
    const src = (typeof grActiveBook !== 'undefined') ? grActiveBook : null;
    if (src && src.series && src.title === title)
        card.dbSeries = { series: src.series, universe: src.universe || '', bookId: src.id };
    try { await annotateLibbyOwnership([card]); } catch (e) { /* best-effort */ }
    openLibbyDetails(card);
}

// Annotate rendered Libby cards with real GreatReads ownership (title+author match
// against our library), then re-render so owned titles show the check + steer the
// popup away from a redundant borrow.
async function annotateLibbyOwnership(list) {
    const libs = (list || []).filter(c => c.kind === 'libby');
    if (!libs.length) return;
    let r;
    try { r = await GreatReads.apiCall('/libby/ownership', { method: 'POST', data: { items: libs.map(c => ({ title: c.title, author: c.author })) } }); }
    catch (e) { return; }
    const res = (r && r.results) || [];
    libs.forEach((c, i) => {
        const o = res[i];
        if (o) {
            c.grOwned = o.owned; c.grBookId = o.book_id; c.calibreId = o.calibre_id;
            c.grOwnedEbook = o.owned_ebook; c.grOwnedAudio = o.owned_audio;   // #225 per-format
        }
    });
    // Store-page hook: re-render the Libby search shelf if it's showing (other
    // pages have no shelf — the popup reads grOwned directly).
    if (typeof shelfStatus !== 'undefined' && shelfStatus === 'libby' && typeof renderLibby === 'function')
        renderLibby(document.getElementById('searchInput').value.trim());
}

// The Libby result currently open in the shared popup (borrow/hold handlers read it).
let libbyActive = null;

// True when GreatReads already owns this title (server-annotated grOwned wins;
// falls back to the engine's Calibre fuzzy match).
// "In your GreatReads library" = ONLY the real title+author match (grOwned, set by
// annotateLibbyOwnership). Do NOT fall back to Libby's own `inLibrary` flag — that means
// "in the OverDrive collection", not that YOU own it, and reading it before the async
// match finished caused false "In library" that flickered off (same-author lookalikes).
const libbyIsOwned = c => !!c.grOwned;

function libbyWaitText(days) {
    if (days == null || days <= 0) return 'wait';
    return `~${days >= 14 ? Math.round(days / 7) + 'w' : days + 'd'} wait`;
}

// Library chooser — one row per credentialed library, available first, each showing
// availability so you can SEE (and pick) where you're borrowing from (item #7).
function libbyLibraryChooser(c) {
    const libs = (c.libraries || []).slice().sort((a, b) => (b.isAvailable ? 1 : 0) - (a.isAvailable ? 1 : 0));
    if (!libs.length) {
        return `<div class="small text-muted">No credentialed library offers this title yet. Add a card's website credentials in the ${typeof openLibby === 'function' ? '<a href="#" onclick="openLibby();return false;">Libby panel</a>' : 'Libby panel (Store page)'}.</div>`;
    }
    const opts = libs.map(l => {
        const hint = l.isAvailable ? 'available now' : libbyWaitText(l.estimatedWaitDays);
        return `<option value="${esc(String(l.cardId))}" data-avail="${l.isAvailable ? 1 : 0}">${esc((l.key || '').toUpperCase())} — ${hint}</option>`;
    }).join('');
    const availCount = libs.filter(l => l.isAvailable).length;
    const summary = availCount
        ? `<span class="text-success">Available now at ${availCount} of ${libs.length} ${libs.length === 1 ? 'library' : 'libraries'}.</span>`
        : `<span class="text-warning">Not available now — you can place a hold.</span>`;
    return `<div class="small mb-1">${summary}</div>
        <label class="form-label small mb-1">Borrow from</label>
        <select id="libbyCardSel" class="form-select form-select-sm mb-2" onchange="libbyRenderAction()">${opts}</select>`;
}

// Render the Borrow/Hold action based on the SELECTED library's availability (item #2)
// and GreatReads ownership (item #6). Called on open + whenever the library changes.
// Pick the card to borrow a given format from: first available library, else first.
function _libbyBestCard(fmt) {
    const libs = (fmt && fmt.libraries) || [];
    const pick = libs.find(l => l.isAvailable) || libs[0];
    return pick ? String(pick.cardId) : '';
}
// Unified 'one book, two formats' actions (#197): a row per available format, each
// with its own Borrow & Download (ebook → .acsm path; audiobook → v-chip Listen).
// App-wide format convention (matches journal/stats): audiobook = orange headphones,
// ebook = blue book. Keep these in one place so it's consistent everywhere.
const LIBBY_FORMAT_SPECS = [
    { media: 'ebook', label: 'Ebook', icon: 'fa-book', color: '#0d6efd', fn: 'libbyBorrow' },
    { media: 'audiobook', label: 'Audiobook', icon: 'fa-headphones', color: '#FF6600', fn: 'libbyBorrowAudiobook' },
];
// #214: per-format library selection (media → cardId). The old code silently
// borrowed from `_libbyBestCard` with no visibility or choice — a library with
// broken website creds (Pueblo) was impossible to route around. Reset per popup.
let _libbyFmtSel = {};
// #298: which cards can actually HARVEST an audiobook. Borrow runs on the odmpy
// chip (all 12 cards); the harvest runs on the browser chip (only signed-in cards),
// so a borrow on a non-harvestable card yields a valid loan that NEVER lands —
// previously offered as "Borrow & Download" with no hint. Empirical set from the
// engine (a card earns it by a real attach or a completed harvest).
let _libbyHarvestCards = null;          // Set of cardId strings, null = not loaded
// #339: cards Libby last refused (expired / bad login), cardId → auth_error. Read
// from the same status call. Sorted last and flagged, so the picker never quietly
// defaults to a card that will only fail once you press Borrow.
let _libbyDeadCards = new Map();
// #497: name + hold slots per card (cardId → {name, holds, holdLimit}), same status call.
let _libbyCardInfo = new Map();
async function libbyLoadHarvestCards(force) {
    if (_libbyHarvestCards && !force) return _libbyHarvestCards;
    try {
        const r = await GreatReads.apiCall('/libby/cards/status', { silent: true });
        const cards = (r && r.cards) || [];
        _libbyHarvestCards = new Set(cards.filter(c => c.can_harvest).map(c => String(c.cardId)));
        _libbyDeadCards = new Map(cards.filter(c => c.card_expired || c.auth_error)
            .map(c => [String(c.cardId), c.auth_error || { reason: 'expired' }]));
        _libbyCardInfo = new Map(cards.map(c => [String(c.cardId), c]));
    } catch (e) {
        if (_libbyHarvestCards) return _libbyHarvestCards;   // a failed refresh keeps what we had
        _libbyHarvestCards = new Set();   // fail CLOSED: unknown => warn, never over-promise
    }
    return _libbyHarvestCards;
}
function libbyCardDead(cardId) {
    return _libbyDeadCards.get(String(cardId)) || null;
}
function libbyDeadLabel(err) {
    return err && err.reason === 'auth_failed' ? 'card sign-in failed' : 'card expired';
}
function libbyCanHarvest(cardId) {
    return !!(_libbyHarvestCards && _libbyHarvestCards.has(String(cardId)));
}
// Explicit Auto / Manual badge for an audiobook row (#298) — shown on BOTH paths so
// the distinction is visible without first switching to a non-harvestable library.
function libbyHarvestBadge(cardId) {
    return libbyCanHarvest(cardId)
        ? '<span class="badge bg-success ms-1" title="This library downloads the audiobook automatically and returns the loan"><i class="fas fa-bolt me-1"></i>Auto</span>'
        : '<span class="badge bg-warning text-dark ms-1" title="This library can\'t be downloaded in-app — the loan stays checked out for you to fetch externally and return"><i class="fas fa-hand me-1"></i>Manual</span>';
}

function _libbyFmtLibs(fmt) {
    // Prefer a harvestable library among equally-available ones (#298) so the
    // default selection is the one that can complete end to end.
    // A card Libby refused (#339) goes last, whatever its availability.
    // The engine can repeat a library several times per edition (#401):
    // keep one entry per card + edition.
    const seen = new Set();
    const libs = (fmt.libraries || []).filter(l => {
        const k = l.cardId + '|' + l.titleId;
        if (seen.has(k)) return false;
        seen.add(k);
        return true;
    });
    return libs.sort((a, b) =>
        ((libbyCardDead(a.cardId) ? 1 : 0) - (libbyCardDead(b.cardId) ? 1 : 0)) ||
        ((b.isAvailable ? 1 : 0) - (a.isAvailable ? 1 : 0)) ||
        (a.isAvailable ? 0 : _libbyWaitDays(a) - _libbyWaitDays(b)) ||   // #497: shortest wait first
        ((libbyCanHarvest(b.cardId) ? 1 : 0) - (libbyCanHarvest(a.cardId) ? 1 : 0)));
}
const _libbyWaitDays = l => (l.estimatedWaitDays == null ? 99999 : l.estimatedWaitDays);

// ── Holds by library (#497) ─────────────────────────────────────────────────
// The search row only knows THAT a title is on hold, not where, so the popup reads the
// real holds list. null = not loaded (or failed): fall back to the plain badge.
let _libbyHolds = null;
let _libbyHoldPanel = null;    // {media, kind:'swap'} | {media, kind:'dupe'} | {media, kind:'cancel', cardId}
let _libbyHoldBusy = null;     // media whose hold is being changed right now
async function libbyLoadHolds() {
    try {
        const r = await GreatReads.apiCall('/libby/holds', { silent: true });
        _libbyHolds = (r && Array.isArray(r.holds)) ? r.holds : null;
    } catch (e) { _libbyHolds = null; }
}
// Your holds on this book in this format: by edition id, or same title + author when
// the hold sits on an edition the search didn't return.
function _libbyHeld(media, fmt) {
    if (!_libbyHolds || !fmt) return [];
    const ids = new Set([String(fmt.titleId), ...(fmt.libraries || []).map(l => String(l.titleId))]);
    const norm = s => (s || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
    const c = libbyActive || {};
    return _libbyHolds.filter(h => ids.has(String(h.id))
        || (h.holdType === media && norm(h.title) === norm(c.title) && norm(h.author) === norm(c.author)));
}
function _libbyCardName(cardId, fallback) {
    const i = _libbyCardInfo.get(String(cardId));
    return (i && i.name) || fallback || 'this library';
}
function _libbyCardFull(cardId) {
    const i = _libbyCardInfo.get(String(cardId));
    return !!(i && i.holdLimit != null && i.holds != null && Number(i.holds) >= Number(i.holdLimit));
}
function _libbyHoldState(h) {
    if (h.isAvailable) return 'ready to borrow';
    return [h.holdPosition != null ? `#${h.holdPosition} in line` : '',
        h.estimatedWaitDays != null ? libbyWaitText(h.estimatedWaitDays) : '',
        h.suspended ? 'paused' : ''].filter(Boolean).join(' · ');
}
// The hold button for the SELECTED library: nothing to do, move, or place.
function _libbyHoldAction(media, held, sel, cls) {
    if (_libbyHoldBusy === media)
        return '<button class="btn btn-sm btn-outline-secondary" disabled><span class="spinner-border spinner-border-sm me-1"></span>Working…</button>';
    if (sel && held.some(h => String(h.cardId) === String(sel.cardId)))
        return '<span class="badge bg-info text-dark"><i class="fas fa-clock me-1"></i>On hold here</span>';
    const move = held.length === 1;
    return `<button class="btn btn-sm ${cls} text-nowrap" onclick="libbyHoldHere('${media}')"><i class="fas ${move ? 'fa-right-left' : 'fa-clock'} me-1"></i>${move ? 'Move hold here' : 'Place hold'}</button>`;
}
// #548: a hold on a format he already has is a wasted slot, so it asks first.
const _libbyOwnsFmt = (c, media) => !!c && ((media === 'ebook' && !!c.grOwnedEbook) || (media === 'audiobook' && !!c.grOwnedAudio));
function _libbyDupeHtml(media) {
    const p = _libbyHoldPanel;
    if (!p || p.kind !== 'dupe' || p.media !== media) return '';
    const dis = _libbyHoldBusy ? ' disabled' : '';
    return `<div class="border-top mt-2 pt-2 small"><div class="mb-1 text-warning fw-semibold"><i class="fas fa-triangle-exclamation me-1"></i>You already have this ${media}. A hold would waste a slot.</div>
        <button class="btn btn-sm btn-outline-secondary me-1"${dis} onclick="libbyHoldPanel(null)">Never mind</button>
        <button class="btn btn-sm btn-outline-warning"${dis} onclick="libbyHoldHere('${media}',null,true)">Hold anyway</button></div>`;
}
// Where the hold is, with cancel / resume. Confirms inline: confirm() pop-ups don't
// reach the user in every app that embeds us.
function _libbyHeldHtml(media, held) {
    const dis = _libbyHoldBusy ? ' disabled' : '';
    return held.map(h => {
        const cid = esc(String(h.cardId)), tid = esc(String(h.id)), p = _libbyHoldPanel;
        const asking = p && p.kind === 'cancel' && p.media === media && String(p.cardId) === String(h.cardId);
        const btns = asking
            ? `<span class="small me-2">Lose your place in line?</span>
               <button class="btn btn-sm btn-danger py-0"${dis} onclick="libbyHoldCancel('${media}','${tid}','${cid}')">Cancel hold</button>
               <button class="btn btn-sm btn-outline-secondary py-0 ms-1"${dis} onclick="libbyHoldPanel(null)">Keep it</button>`
            : `${h.suspended ? `<button class="btn btn-sm btn-outline-primary py-0 me-1"${dis} onclick="libbyHoldResume('${media}','${tid}','${cid}')">Resume</button>` : ''}
               <button class="btn btn-sm btn-outline-danger py-0"${dis} onclick="libbyHoldPanel('${media}','cancel','${cid}')">Cancel hold</button>`;
        return `<div class="mt-1 small libby-held"><i class="fas fa-location-dot me-1 text-info"></i>Your hold is at <strong>${esc(_libbyCardName(h.cardId, h.libraryName))}</strong>
            <div class="text-muted">${esc(_libbyHoldState(h))}</div><div class="mt-1">${btns}</div></div>`;
    }).join('');
}
// Card full: pick which of that library's holds to give up.
function _libbySwapHtml(media, sel) {
    const p = _libbyHoldPanel;
    if (!p || p.kind !== 'swap' || p.media !== media || !sel) return '';
    const i = _libbyCardInfo.get(String(sel.cardId));
    const mine = (_libbyHolds || []).filter(h => String(h.cardId) === String(sel.cardId))
        .sort((a, b) => _libbyWaitDays(b) - _libbyWaitDays(a));
    const name = esc(_libbyCardName(sel.cardId, (sel.key || '').toUpperCase()));
    const used = i && i.holdLimit != null ? ` (${i.holds} of ${i.holdLimit})` : '';
    const dis = _libbyHoldBusy ? ' disabled' : '';
    const close = `<button class="btn btn-sm btn-outline-secondary"${dis} onclick="libbyHoldPanel(null)">Never mind</button>`;
    if (!mine.length) return `<div class="small mt-2 text-danger">${name} won't take another hold${used}. ${close}</div>`;
    const opts = mine.map(h => `<option value="${esc(String(h.id))}">${h.holdType === 'audiobook' ? '🎧 ' : ''}${esc(h.title)} — ${esc(_libbyHoldState(h))}</option>`).join('');
    return `<div class="border-top mt-2 pt-2 small"><div class="mb-1"><strong>${name} is full${used}.</strong> Which hold should go?</div>
        <select id="libbySwapSel" class="form-select form-select-sm mb-2"${dis} onchange="document.getElementById('libbySwapGo').disabled=!this.value"><option value="">Pick a hold to give up…</option>${opts}</select>
        <button id="libbySwapGo" class="btn btn-sm btn-warning me-1" disabled onclick="libbyHoldHere('${media}',document.getElementById('libbySwapSel').value)"><i class="fas fa-right-left me-1"></i>Swap</button>${close}</div>`;
}
function libbyHoldPanel(media, kind, cardId) {
    _libbyHoldPanel = media ? { media, kind, cardId } : null;
    libbyRenderAction();
}
const _libbyHoldCall = (action, titleId, cardId, keep) => GreatReads.apiCall('/libby/holds/' + action,
    { method: 'POST', data: { title_id: String(titleId), card_id: String(cardId), ...(keep ? { keep: true } : {}) }, silent: true });
// Run one hold change: lock the buttons, then re-read holds + slots so the popup shows
// what Libby really has, whether or not the change worked.
async function _libbyHoldRun(media, fn) {
    if (_libbyHoldBusy) return;
    _libbyHoldBusy = media;
    libbyRenderAction();
    let next = null;
    try { next = await fn(); }
    finally {
        await Promise.all([libbyLoadHolds(), libbyLoadHarvestCards(true)]);
        _libbyHoldBusy = null;
        _libbyHoldPanel = next || null;
        libbyRenderAction();
        if (typeof shelfStatus !== 'undefined' && shelfStatus === 'holds' && typeof loadLibbyLoansHolds === 'function')
            loadLibbyLoansHolds('holds');
    }
}
function libbyHoldCancel(media, titleId, cardId) {
    return _libbyHoldRun(media, async () => {
        try { await _libbyHoldCall('cancel', titleId, cardId); showToast('Hold cancelled.', 'success'); }
        catch (e) { showToast(libbyErrMsg(e, 'cancel'), 'danger'); }
    });
}
function libbyHoldResume(media, titleId, cardId) {
    return _libbyHoldRun(media, async () => {
        try { await _libbyHoldCall('unsuspend', titleId, cardId); showToast('Hold resumed.', 'success'); }
        catch (e) { showToast(libbyErrMsg(e, 'resume'), 'danger'); }
    });
}
// Place this format's hold at the selected library. Already held elsewhere → a move:
// the new hold goes in BEFORE the old one is cancelled, so a failure never costs the
// old place in line. dropId = a hold on the same card to give up first (card full).
function libbyHoldHere(media, dropId, sure) {
    const c = libbyActive, fmt = c && c.formats && c.formats[media];
    const sel = fmt && _libbyFmtSelected(media, fmt);
    if (!sel) { showToast('No library card available for a hold.', 'warning'); return; }
    const card = String(sel.cardId), tid = String(sel.titleId || fmt.titleId);
    const name = _libbyCardName(card, (sel.key || '').toUpperCase());
    const held = _libbyHeld(media, fmt);
    const old = held.length === 1 && String(held[0].cardId) !== card ? held[0] : null;
    if (!dropId && !sure && _libbyOwnsFmt(c, media)) { libbyHoldPanel(media, 'dupe'); return; }
    if (!dropId && _libbyCardFull(card)) { libbyHoldPanel(media, 'swap'); return; }
    const drop = dropId ? (_libbyHolds || []).find(h => String(h.id) === String(dropId) && String(h.cardId) === card) : null;
    if (dropId && !drop) return;
    return _libbyHoldRun(media, async () => {
        if (drop) {
            try { await _libbyHoldCall('cancel', drop.id, card); }
            catch (e) { showToast(`Couldn’t give up “${drop.title}”, so nothing changed. ${libbyErrMsg(e, 'cancel')}`, 'danger'); return; }
        }
        try { await _libbyHoldCall('place', tid, card, _libbyOwnsFmt(c, media)); }   // owned → he said "Hold anyway"
        catch (e) {
            const why = libbyErrMsg(e, 'hold');
            if (drop) {
                let back = true;
                try { await _libbyHoldCall('place', drop.id, card); } catch (e2) { back = false; }
                showToast(back ? `The new hold failed, so “${drop.title}” is back on hold, at the end of the line. ${why}`
                    : `The new hold failed and “${drop.title}” couldn’t be put back. ${why}`, 'danger');
            } else if (/limit|maximum|too many/i.test(why)) {
                showToast(`${name} won’t take another hold.`, 'warning');
                return { media, kind: 'swap' };
            } else showToast(why, 'danger');
            return;
        }
        const gone = drop ? ` “${drop.title}” was dropped.` : '';
        if (old) {
            try { await _libbyHoldCall('cancel', old.id, old.cardId); }
            catch (e) { showToast(`On hold at ${name}, but the old hold at ${_libbyCardName(old.cardId, old.libraryName)} is still there.${gone}`, 'warning'); return; }
        }
        showToast(`${old ? 'Hold moved to' : 'On hold at'} ${name}.${gone}`, 'success');
    });
}
function _libbyFmtSelected(media, fmt) {
    const libs = _libbyFmtLibs(fmt);
    const want = _libbyFmtSel[media];
    return libs.find(l => String(l.cardId) === String(want)) || libs[0] || null;
}
function libbyFmtPick(media, cardId) {
    _libbyFmtSel[media] = cardId;
    _libbyHoldPanel = null;
    libbyRenderAction();   // Borrow vs Place-hold follows the chosen library
}
function libbyFormatsHtml(c) {
    const f = c.formats || {};
    const owned = libbyIsOwned(c);
    const rows = [];
    for (const s of LIBBY_FORMAT_SPECS) {
        const fmt = f[s.media];
        const label = `<i class="fas ${s.icon} me-2" style="color:${s.color};"></i><strong>${s.label}</strong>`;
        if (!fmt) {
            // Only assert "not on Libby" when the search actually checked this format
            // (a unified search). For a single-media/series result, stay silent.
            if (c.formatsComplete) {
                rows.push(`<div class="d-flex align-items-center justify-content-between border rounded px-2 py-1 mb-1 opacity-50">
                    <span>${label} · <span class="text-muted small">not on Libby</span></span></div>`);
            }
            continue;
        }
        const libs = _libbyFmtLibs(fmt);
        const sel = _libbyFmtSelected(s.media, fmt);
        // #497: the holds list is the truth once loaded; the search flag until then.
        const held = _libbyHeld(s.media, fmt);
        const onHold = _libbyHolds ? held.length > 0 : fmt.onHold;
        const card = sel ? String(sel.cardId) : '';
        // #310: the engine collapses editions, so fmt.titleId may be an edition the
        // chosen library doesn't own (Piranesi: PPLD owns 13355896, not 6320985 →
        // TitleNoLongerAvailable). Borrow/hold with the selected library's own edition.
        const tid = (sel && sel.titleId) || fmt.titleId;
        // Per-format ownership (#225): an owned format leads with "In Library"
        // rather than a primary Borrow button — but still offers a deliberate
        // re-borrow so a bad copy can be replaced (#292).
        const ownThis = _libbyOwnsFmt(c, s.media);
        // #298: audiobooks only harvest on a card attached to the browser chip. On
        // any other card the borrow still works, but it's borrow-only (no harvest
        // attempt) and the loan stays out for manual fetch + return.
        // #401: onHold is title-level, so a hold at ONE library must not block
        // borrowing a copy another library has on the shelf right now.
        const canBorrow = !!(sel && sel.isAvailable);
        const manual = s.media === 'audiobook' && canBorrow && !libbyCanHarvest(sel.cardId);
        const borrowFn = manual ? 'libbyBorrowAudiobookManual' : s.fn;
        const harvestBadge = (s.media === 'audiobook' && canBorrow && !(ownThis && onHold))
            ? libbyHarvestBadge(sel.cardId) : '';
        const onHoldBadge = '<span class="badge bg-info text-dark me-1"><i class="fas fa-clock me-1"></i>On hold</span>';
        let action, avail;
        if (ownThis) {
            // #292: owning a format is NOT evidence the file is any good — a bad
            // or incomplete copy can only be replaced by borrowing it again, and
            // #225 had made owned rows completely inert (badge only, chooser
            // hidden), so a book owned in both formats offered nothing to click.
            // Keep "In Library" as the primary signal, but attach a deliberate,
            // visually-subordinate re-borrow (outline, never primary) so it can
            // never be mistaken for the normal borrow path.
            const badge = '<span class="badge bg-success"><i class="fas fa-check me-1"></i>In Library</span>';
            let again;
            if (onHold && !_libbyHolds) {
                again = '<span class="badge bg-info text-dark ms-1"><i class="fas fa-clock me-1"></i>On hold</span>';
            } else if (sel && sel.isAvailable) {
                again = `<button class="btn btn-sm btn-outline-secondary ms-1" title="Borrow again to replace your copy"
                    onclick="${borrowFn}('${tid}','${card}',this)"><i class="fas fa-rotate me-1"></i>Borrow again${manual ? ' (manual)' : ''}</button>`;
            } else {
                again = ' ' + _libbyHoldAction(s.media, held, sel, 'btn-outline-secondary');
            }
            action = badge + again;
            avail = '<span class="text-success small">In your library</span>';
        } else if (onHold && !canBorrow && !_libbyHolds) {
            action = onHoldBadge;
            avail = '<span class="text-info small">On hold</span>';
        } else if (canBorrow) {
            const heldBadge = onHold ? onHoldBadge : '';
            if (manual) {
                action = heldBadge + `<button class="btn btn-sm btn-outline-primary" title="This library can't be downloaded automatically — borrow and fetch it with the external tool; the loan stays checked out for you to return"
                    onclick="${borrowFn}('${tid}','${card}',this)"><i class="fas fa-hand me-1"></i>Borrow (manual)</button>`;
                avail = '<span class="text-warning small fw-semibold">Available · manual download</span>';
            } else {
                action = heldBadge + `<button class="btn btn-sm btn-primary" onclick="${s.fn}('${tid}','${card}',this)"><i class="fas fa-cloud-arrow-down me-1"></i>Borrow &amp; Download</button>`;
                avail = '<span class="text-success small fw-semibold">Available now</span>';
            }
            if (onHold) avail = '<span class="text-success small fw-semibold">On hold · available now here</span>';
        } else {
            action = _libbyHoldAction(s.media, held, sel, 'btn-outline-warning');
            // Held here: your own place in line (below) counts, not a newcomer's wait.
            avail = held.some(h => String(h.cardId) === card) ? '<span class="text-info small">On hold</span>'
                : `<span class="text-warning small">${esc(libbyWaitText(sel ? sel.estimatedWaitDays : fmt.estimatedWaitDays))}</span>`;
        }
        // Library chooser (#214): always show WHERE this borrow/hold goes — a
        // select when there's a choice, plain text when there's exactly one.
        // Owned formats (#225) don't need it.
        // Owned rows now DO get the chooser (#292) — a re-borrow still has to say
        // which library it comes from. Only an on-hold row has nothing to choose.
        let fromHtml = '';
        if (ownThis && onHold && !_libbyHolds) {
            fromHtml = '';
        } else if (libs.length > 1) {
            // #497: sorted, so the first live library is the shortest wait when none has it in.
            const best = !libs[0].isAvailable && !libbyCardDead(libs[0].cardId) && libs[0].estimatedWaitDays != null ? libs[0] : null;
            const tags = l => (l === best ? ' · shortest' : '')
                + (held.some(h => String(h.cardId) === String(l.cardId)) ? ' · your hold' : '')
                + (!l.isAvailable && _libbyCardFull(l.cardId) ? ' · holds full' : '');
            const opts = libs.map(l =>
                `<option value="${esc(String(l.cardId))}"${String(l.cardId) === card ? ' selected' : ''}>${esc((l.key || '').toUpperCase())} — ${libbyCardDead(l.cardId) ? '⚠ ' + libbyDeadLabel(libbyCardDead(l.cardId)) : (l.isAvailable ? 'available now' : esc(libbyWaitText(l.estimatedWaitDays)))}${tags(l)}</option>`).join('');
            fromHtml = `<div class="small text-muted mt-1">from <select class="form-select form-select-sm d-inline-block w-auto py-0" style="font-size:.75rem;max-width:calc(100% - 3rem);"${_libbyHoldBusy ? ' disabled' : ''}
                onchange="libbyFmtPick('${s.media}', this.value)">${opts}</select></div>`;
        } else if (sel) {
            fromHtml = `<div class="small text-muted mt-1">from ${esc((sel.key || '').toUpperCase())}</div>`;
        }
        const manualNote = manual
            ? `<div class="small text-warning mt-1"><i class="fas fa-circle-info me-1"></i>` +
              `This library isn't set up for automatic audiobook download — borrowing here keeps the ` +
              `loan checked out for you to fetch externally and return manually.</div>`
            : '';
        const dead = sel ? libbyCardDead(sel.cardId) : null;
        const deadNote = dead
            ? `<div class="small text-danger mt-1"><i class="fas fa-id-card me-1"></i>` +
              `Libby refused this ${esc((sel.key || '').toUpperCase())} card (${libbyDeadLabel(dead)}${dead.message ? ': ' + esc(dead.message) : ''}). ` +
              `Pick another library, or update the card under Libraries &amp; cards.</div>`
            : '';
        rows.push(`<div class="border rounded px-2 py-1 mb-1">
            <div class="d-flex align-items-center justify-content-between"><span>${label}${harvestBadge} · ${avail}</span>${action}</div>${_libbyHeldHtml(s.media, held)}${ownThis && held.length ? '<div class="small text-warning mt-1"><i class="fas fa-triangle-exclamation me-1"></i>You already have this format, so this hold is wasting a slot.</div>' : ''}${fromHtml}${_libbyDupeHtml(s.media)}${_libbySwapHtml(s.media, sel)}${deadNote}${manualNote}</div>`);
    }
    return rows.length ? rows.join('') : '<div class="small text-muted">Not found on Libby.</div>';
}
function libbyRenderAction() {
    const c = libbyActive; if (!c) return;
    const box = document.getElementById('libbyAction'); if (!box) return;
    // Unified result → per-format actions (#197).
    if (c.formats) { box.innerHTML = libbyFormatsHtml(c); return; }
    const libs = c.libraries || [];
    if (!libs.length) { box.innerHTML = ''; return; }
    if (c.onHold) { box.innerHTML = '<span class="badge bg-info text-dark"><i class="fas fa-clock me-1"></i>Already on hold</span>'; return; }
    const sel = document.getElementById('libbyCardSel');
    const opt = sel && sel.selectedOptions[0];
    const available = opt ? opt.dataset.avail === '1' : libs.some(l => l.isAvailable);
    // #191: audiobooks download via the bona-fide chip + Listen harvest; ebooks keep
    // the .acsm path. Route the borrow button to the right handler + label.
    const isAudio = (c.mediaType || (c._row && c._row.type)) === 'audiobook';
    // #298: same Auto/Manual split as the per-format rows.
    const manual = isAudio && available && !libbyCanHarvest(_libbySelectedCard());
    const fn = manual ? 'libbyBorrowAudiobookManual()' : isAudio ? 'libbyBorrowAudiobook()' : 'libbyBorrow()';
    const lbl = manual ? 'Borrow audiobook (manual)' : isAudio ? 'Borrow &amp; Download audiobook' : 'Borrow &amp; Download';
    const icon = manual ? 'fa-hand' : isAudio ? 'fa-headphones' : 'fa-cloud-arrow-down';
    const badge = (isAudio && available) ? libbyHarvestBadge(_libbySelectedCard()) : '';
    const borrowBtn = `<button id="libbyBorrowBtn" class="btn btn-sm ${manual ? 'btn-outline-primary' : 'btn-primary'}" onclick="${fn}"><i class="fas ${icon} me-2"></i>${lbl}</button>${badge}`;
    if (libbyIsOwned(c)) {
        // Owned → don't push a borrow; offer it only as a de-emphasized secondary.
        box.innerHTML = available
            ? `<button class="btn btn-sm btn-outline-secondary" onclick="${fn}"><i class="fas ${icon} me-2"></i>Borrow another copy</button>`
            : `<button id="libbyHoldBtn" class="btn btn-sm btn-outline-secondary" onclick="libbyPlaceHold()"><i class="fas fa-clock me-2"></i>Place hold</button>`;
        return;
    }
    box.innerHTML = available
        ? borrowBtn
        : `<button id="libbyHoldBtn" class="btn btn-sm btn-warning" onclick="libbyPlaceHold()"><i class="fas fa-clock me-2"></i>Place hold</button>
           <span class="small text-muted ms-2">Not available now at the selected library.</span>`;
}

// Open a Libby search result in the shared cover-tap popup with rich metadata,
// Borrow/Hold actions, and the FULL series (incl. foreign titles) from OverDrive.
// (book.series is blanked so the DB-only series strip doesn't duplicate ours.)
async function openLibbyDetails(c) {
    libbyActive = c;
    _libbyFmtSel = {};   // #214: library picks are per-popup
    _libbyHoldPanel = null;
    // Resolve real GreatReads ownership BEFORE rendering so the "In library" state is
    // correct on first paint (no flicker / false positive from a pending match).
    if (c.grOwned == null) { try { await annotateLibbyOwnership([c]); } catch (e) { c.grOwned = false; } }
    // Same for harvest capability (#298) — the Auto/Manual distinction must be right
    // on first paint, or the user acts on a promise we can't keep. Cached per page load.
    try { await libbyLoadHarvestCards(); } catch (e) {}
    if (libbyActive !== c) return;   // superseded while awaiting
    const book = {
        id: null, title: c.title, author: c.author, series: '', universe: '',
        series_number: c.series_number, cover_url: c.cover_url || null,
        date_published: (c._row && c._row.publishDate) || '', genre: '',
        cover: false, inventory: [], readings: [],
    };
    // NOTE: the shared popup ignores opts.extraInfoHtml (retired in #120) — only
    // opts.actionsHtml renders. So the whole Libby panel goes through actionsHtml.
    // No top banner (#225): ownership is shown per-format in the action rows below
    // ("In Library" vs Borrow/Hold) — that's where it's actionable.
    // Add-to-Wishlist for titles you don't already have (#170) — handy when a title is
    // only holdable, or you just want to track it.
    const wishBtn = libbyIsOwned(c) ? ''
        : `<button class="btn btn-sm btn-outline-primary w-100 mb-2" id="libbyWishBtn" onclick="grLibbyAddWishlist(libbyActive)"><i class="fas fa-bookmark me-2"></i>Add to Wishlist</button>`;
    // Unified results carry per-format cards, so skip the single-card chooser (#197).
    const chooser = c.formats ? '' : libbyLibraryChooser(c);
    const actionsHtml = `${wishBtn}<div id="libbyRich" class="mb-2 w-100"></div>${chooser}<div id="libbyAction" class="mt-1 mb-2 w-100"></div><div id="libbySeries" class="w-100"></div>`;

    GreatReads.openBookActions(book, {
        title: c.title, actionsHtml,
        editBook: false, sessions: false, highlights: false,
        onShow: () => {
            libbyRenderAction();
            // #497: where the holds are + current hold slots, filled in when they arrive.
            if (!_libbyHoldBusy) Promise.all([libbyLoadHolds(), libbyLoadHarvestCards(true)]).then(() => { if (libbyActive === c) libbyRenderAction(); });
            libbyLoadRich(c); libbyLoadSeries(c); },
    });
}

// Rich metadata (synopsis, genre chips, ratings, publisher/language) from the engine.
async function libbyLoadRich(c) {
    const box = document.getElementById('libbyRich'); if (!box) return;
    box.innerHTML = '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span>Loading details…</div>';
    let d;
    try {
        d = await GreatReads.apiCall('/libby/book-details', { method: 'POST', data: {
            title_id: c.title_id, book: { id: c.title_id, title: c.title, author: c.author, cover: c.cover_url, libraries: c.libraries },
        } });
    } catch (e) { box.innerHTML = ''; return; }
    if (libbyActive !== c) return;   // popup navigated away
    const b = (d && d.book) || d || {};
    const ratings = [];
    if (b.myRating != null) ratings.push(`<span class="badge bg-primary" title="Your rating in GreatReads">★ You ${b.myRating}</span>`);
    if (b.communityRating != null) ratings.push(`<span class="badge bg-secondary" title="Community rating">★ ${b.communityRating}</span>`);
    const meta = [];
    if (b.series && b.seriesIndex != null && b.seriesIndex !== '') meta.push(`${esc(b.series)} #${esc(String(b.seriesIndex))}`);
    if (b.publisher) meta.push(esc(b.publisher));
    if ((b.languages || []).length) meta.push(esc(b.languages[0]));
    if (b.pageCount) meta.push(`${b.pageCount} pp`);
    if (b.rating) meta.push(esc(b.rating));
    const chips = (b.subjects || []).slice(0, 10).map(s => `<span class="badge bg-light text-dark border me-1 mb-1">${esc(s)}</span>`).join('');
    const desc = (b.description || '').trim();
    const descHtml = desc
        ? `<div class="small mt-2" style="max-height:9em;overflow:auto;white-space:pre-line;text-align:justify;hyphens:auto;">${esc(desc)}</div>` : '';
    box.innerHTML = (ratings.length ? `<div class="mb-1">${ratings.join(' ')}</div>` : '')
        + (meta.length ? `<div class="small text-muted">${meta.join(' · ')}</div>` : '')
        + (chips ? `<div class="mt-2">${chips}</div>` : '')
        + descHtml;
}

// Full series (all titles, incl. ones not in our DB) with per-library availability.
let libbySeriesRows = [];
async function libbyLoadSeries(c) {
    const box = document.getElementById('libbySeries'); if (!box) return;
    const sid = (c._row && c._row.seriesId) || '';
    const sname = c.series || '';
    if (!sid && !sname && !c.dbSeries) { box.innerHTML = ''; return; }
    box.innerHTML = '<hr class="my-2"><div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span>Loading series…</div>';
    let rows = [];
    if (sid || sname) {
        const qs = sid ? ('series_id=' + encodeURIComponent(sid)) : ('series_name=' + encodeURIComponent(sname));
        try { const d = await GreatReads.apiCall('/libby/series-books?' + qs); rows = (d && d.results) || []; }
        catch (e) { rows = []; }
        if (libbyActive !== c) return;
    }
    // #333: the engine's series lookup is ebook-only, so an audiobook-only series
    // (Long Price Quartet) comes back empty. Fall back to our own DB series strip.
    if (rows.length <= 1) { await libbyLoadDbSeries(c, box); return; }
    rows.sort((a, b) => (parseFloat(a.seriesIndex) || 999) - (parseFloat(b.seriesIndex) || 999));
    libbySeriesRows = rows;
    // Tag each series entry with real GreatReads ownership so owned ones show
    // "In library" instead of an availability/wait badge (#164).
    rows.forEach(r => { r.kind = 'libby'; });
    try { await annotateLibbyOwnership(rows); } catch (e) { /* best-effort */ }
    if (libbyActive !== c) return;
    const mini = rows.map((r, i) => libbySeriesMini(r, i)).join('');
    box.innerHTML = `<hr class="my-2"><div class="text-muted small mb-2"><i class="fas fa-layer-group me-1"></i>In this series (${rows.length}) — full series on Libby</div><div class="row g-2">${mini}</div>`;
}

// DB series strip (#333) for when Libby has no series rows: the kept DB series first
// (its name can differ from Libby's — "The Long Price Quartet"), then Libby's name.
async function libbyLoadDbSeries(c, box) {
    const tries = [];
    if (c.dbSeries) tries.push([c.dbSeries.series, c.dbSeries.universe]);
    if (c.series) tries.push([c.series, '']);
    let list = [];
    for (const [series, universe] of tries) {
        try { list = await grFetchSeries(series, universe); } catch (e) { list = []; }
        if (libbyActive !== c) return;
        if (list.length > 1) break;
    }
    if (list.length <= 1) { box.innerHTML = ''; return; }
    const cur = c.dbSeries ? c.dbSeries.bookId : (c.grBookId != null ? c.grBookId : null);
    box.innerHTML = `<hr class="my-2"><div class="text-muted small mb-2"><i class="fas fa-layer-group me-1"></i>In this series (${list.length})</div>`
        + `<div class="row g-2">${list.map(x => grSeriesMini(x, cur, false)).join('')}</div>`;
}

function libbySeriesMini(r, i) {
    const cover = r.cover
        ? `<img src="${r.cover}" alt="" loading="lazy" style="width:100%;height:100%;object-fit:cover;" onerror="this.style.display='none';this.nextElementSibling.style.display='flex';"><div style="display:none;width:100%;height:100%;align-items:center;justify-content:center;"><i class="fas fa-book text-muted"></i></div>`
        : '<div style="display:flex;width:100%;height:100%;align-items:center;justify-content:center;"><i class="fas fa-book text-muted"></i></div>';
    const avail = libbyIsOwned(r) ? '<span class="badge bg-primary" style="font-size:.6rem;">In library</span>'
        : r.isAvailable ? '<span class="badge bg-success" style="font-size:.6rem;">Available</span>'
        : r.onHold ? '<span class="badge bg-info text-dark" style="font-size:.6rem;">On hold</span>'
        : `<span class="badge bg-warning text-dark" style="font-size:.6rem;">${esc(libbyWaitText(r.estimatedWaitDays))}</span>`;
    const idx = (r.seriesIndex !== '' && r.seriesIndex != null) ? `#${esc(String(r.seriesIndex))} ` : '';
    return `<div class="col-4 col-md-3"><div class="gba-clickable" style="cursor:pointer;" onclick="libbyOpenSeriesItem(${i})" title="${esc(dispTitle(r.title))}">
        <div style="aspect-ratio:2/3;background:var(--gr-fill-2);border-radius:4px;overflow:hidden;">${cover}</div>
        <div class="small text-truncate mt-1">${idx}${esc(dispTitle(r.title))}</div>
        <div>${avail}</div></div></div>`;
}

async function libbyOpenSeriesItem(i) {
    const r = libbySeriesRows[i]; if (!r) return;
    // Series rows are ebook-only (#331), so resolve the entry through the same unified
    // search a direct open uses — that row knows the audiobook too. Match on the
    // ebook's titleId first, then the title; fall back to the series row.
    let row = r;
    try {
        const d = await GreatReads.apiCall(`/libby/search?q=${encodeURIComponent((r.title + ' ' + (r.author || '')).trim())}&library=all&page=1&per_page=10`);
        const rows = ((d && d.results) || []).filter(x => x.formats);
        const m = rows.find(x => x.formats.ebook && String(x.formats.ebook.titleId) === String(r.id))
            || grPickLibbyMatch(rows, r.title);
        if (m) row = Object.assign({}, m, { series: m.series || r.series, seriesIndex: m.seriesIndex ?? r.seriesIndex, seriesId: m.seriesId || r.seriesId });
    } catch (e) { /* best-effort: open the ebook-only row */ }
    const card = libbyRowToCard(row);
    try { await annotateLibbyOwnership([card]); } catch (e) { /* best-effort */ }
    openLibbyDetails(card);
}

function _libbySelectedCard() {
    const sel = document.getElementById('libbyCardSel');
    if (sel && sel.value) return sel.value;
    const first = (libbyActive && libbyActive.libraries || [])[0];
    return first ? String(first.cardId) : '';
}
// The edition the given card's library actually owns (#310); falls back to the
// row's collapsed id until every engine response carries libraries[].titleId.
function _libbyTitleIdFor(cardId) {
    const c = libbyActive; if (!c) return '';
    const lib = (c.libraries || []).find(l => String(l.cardId) === String(cardId));
    return String((lib && lib.titleId) || c.title_id);
}

// Borrow → fulfill → .acsm → watcher → Calibre → GreatReads. ASYNC (#186): the engine
// borrow can take minutes via the OverDrive-website path — long enough to trip a
// reverse-proxy gateway timeout — so we kick it off in the background (returns a
// request_id immediately) and poll status. No request is held open for minutes.
function _libbyResetBorrowBtn() {
    const btn = document.getElementById('libbyBorrowBtn');
    const hold = document.getElementById('libbyHoldBtn');
    const isAudio = libbyActive && (libbyActive.mediaType || (libbyActive._row && libbyActive._row.type)) === 'audiobook';
    if (btn) {
        btn.disabled = false;
        btn.innerHTML = isAudio
            ? '<i class="fas fa-headphones me-2"></i>Borrow &amp; Download audiobook'
            : '<i class="fas fa-cloud-arrow-down me-2"></i>Borrow & Download';
    }
    if (hold) hold.disabled = false;
}
// #550: button text for the engine's status trail. Its "Retrying" is the normal
// handover from the direct download (OverDrive refuses it) to the library website.
function libbyStepText(status) {
    return { Requested: 'Borrowing', Routing: 'Borrowing' }[status] || 'Downloading';
}
async function libbyBorrow(titleId, cardId, btn) {
    const c = libbyActive; if (!c) return;
    cardId = cardId || _libbySelectedCard();
    titleId = titleId || _libbyTitleIdFor(cardId);   // #310: that library's own edition
    btn = btn || document.getElementById('libbyBorrowBtn');
    if (!cardId) { showToast('No library card available to borrow on.', 'warning'); return; }
    const orig = btn ? btn.innerHTML : '';
    const reset = () => { if (btn) { btn.disabled = false; btn.innerHTML = orig; } };
    const hold = document.getElementById('libbyHoldBtn');
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Borrowing…'; }
    if (hold) hold.disabled = true;

    let reqId;
    try {
        const r = await GreatReads.apiCall('/libby/download-async', { method: 'POST', data: { title_id: titleId, card_id: cardId, title: c.title }, silent: true });
        reqId = r && r.request_id;
    } catch (e) {
        showToast(libbyErrMsg(e, 'borrow'), 'danger'); reset(); return;
    }
    if (!reqId) { showToast('Couldn’t start the borrow — try again.', 'danger'); reset(); return; }
    showToast(`Borrowing “${c.title}” (ebook) — this runs in the background (up to a few minutes).`, 'info');

    const started = Date.now();
    const poll = async () => {
        let s = null;
        try { s = await GreatReads.apiCall('/libby/download-status?request_id=' + encodeURIComponent(reqId), { silent: true }); } catch (e) {}
        if (s && s.done) {
            if (s.ok) {
                showToast(`“${c.title}” ebook downloaded${s.library ? ' from ' + s.library : ''} — importing into GreatReads shortly.`, 'success');
                if (btn) btn.innerHTML = '<i class="fas fa-check me-2"></i>Downloaded';
                c.inLibrary = true;
                if (typeof refreshImportBadge === 'function') refreshImportBadge();   // #137 — Store tray badge
            } else {
                showToast(s.detail || 'Borrow failed — check this card’s saved credentials in the Libby panel.', 'danger');
                reset();
            }
            return;
        }
        if (Date.now() - started > 5 * 60 * 1000) {   // safety cap ~5 min
            showToast('Still working in the background — check your Loans / Newly-Imported shortly.', 'info');
            reset();
            return;
        }
        if (btn && s && s.status) btn.innerHTML = `<span class="spinner-border spinner-border-sm me-2"></span>${libbyStepText(s.status)}…`;
        setTimeout(poll, 3000);
    };
    setTimeout(poll, 3000);
}

// Audiobook borrow → download (#191). Unlike the ebook path this drives a headless
// Libby session to fulfil via the bona-fide (prbn:v) chip, harvest the OverDrive
// Listen player's MP3 parts into /audiobooks; the loan goes back by itself days later (#556). It's ONE
// background job in the engine (single global status), pollable while it runs.
function libbyQueuedText(r) {
    return `Queued behind ${r.behind ? `“${r.behind}”` : 'another audiobook'}`;
}
async function libbyBorrowAudiobook(titleId, cardId, btn) {
    const c = libbyActive; if (!c) return;
    cardId = cardId || _libbySelectedCard();
    titleId = titleId || _libbyTitleIdFor(cardId);   // #310: that library's own edition
    btn = btn || document.getElementById('libbyBorrowBtn');
    if (!cardId) { showToast('No library card available to borrow on.', 'warning'); return; }
    const orig = btn ? btn.innerHTML : '';
    const reset = () => { if (btn) { btn.disabled = false; btn.innerHTML = orig; } };
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Starting…'; }
    let r;
    try {
        r = await GreatReads.apiCall('/libby/audiobook/download', { method: 'POST', silent: true,
            data: { title_id: titleId, card_id: cardId, title: c.title, borrow: true } });
    } catch (e) {
        showToast(libbyErrMsg(e, 'borrow'), 'danger'); reset(); return;
    }
    showToast(r && r.queued
        ? `${libbyQueuedText(r)}. “${c.title}” downloads by itself when it's next.`
        : `Downloading “${c.title}” audiobook — this runs in the background (several minutes for a full book).`, 'info');
    let started = Date.now();
    const poll = async () => {
        let s = null;
        try { s = await GreatReads.apiCall(`/libby/audiobook/download/status?title_id=${encodeURIComponent(titleId)}`, { silent: true }); } catch (e) {}
        if (s && s.active === false && s.phase) {
            if (s.phase === 'done') {
                showToast(`“${s.title || c.title}” audiobook downloaded (${s.parts_total} parts) — Audiobookshelf will pick it up.`, 'success');
                if (btn) btn.innerHTML = '<i class="fas fa-check me-2"></i>Downloaded';
                c.inLibrary = true;
            } else if (s.phase === 'error') {
                showToast(s.message || 'Audiobook download failed.', 'danger');
                reset();
            } else {
                reset();
            }
            return;
        }
        if (s && s.phase === 'queued') {
            started = Date.now();   // waiting its turn doesn't count towards the time limit
            if (btn) btn.innerHTML = '<i class="fas fa-clock me-2"></i>Queued';
            setTimeout(poll, 10000); return;
        }
        if (Date.now() - started > 30 * 60 * 1000) {
            showToast('Still downloading in the background — check Audiobookshelf shortly.', 'info');
            reset(); return;
        }
        if (btn && s && s.active) {
            const prog = s.parts_total ? ` ${s.parts_done}/${s.parts_total}` : '';
            const ph = ({ borrow: 'Borrowing', chip: 'Preparing', open: 'Opening', download: 'Downloading', return: 'Returning' })[s.phase] || 'Working';
            btn.innerHTML = `<span class="spinner-border spinner-border-sm me-2"></span>${ph}${prog}…`;
        }
        setTimeout(poll, 4000);
    };
    setTimeout(poll, 3000);
}

// Manual audiobook borrow (#298): the selected card can't harvest, so this is a
// borrow ONLY — no harvest attempt that is certain to fail (~10 min) and no
// auto-return. The loan stays checked out for the external tool; the backend logs
// it as a deliberate manual borrow, not an error.
async function libbyBorrowAudiobookManual(titleId, cardId, btn) {
    const c = libbyActive; if (!c) return;
    cardId = cardId || _libbySelectedCard();
    titleId = titleId || _libbyTitleIdFor(cardId);   // #310: that library's own edition
    btn = btn || document.getElementById('libbyBorrowBtn');
    if (!cardId) { showToast('No library card available to borrow on.', 'warning'); return; }
    const orig = btn ? btn.innerHTML : '';
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Borrowing…'; }
    try {
        await GreatReads.apiCall('/libby/audiobook/borrow-manual', { method: 'POST', silent: true,
            data: { title_id: titleId, card_id: cardId, title: c.title } });
    } catch (e) {
        showToast(libbyErrMsg(e, 'borrow'), 'danger');
        if (btn) { btn.disabled = false; btn.innerHTML = orig; }
        return;
    }
    showToast(`Borrowed “${c.title}” audiobook — fetch it with the external tool, then return the loan in Libby.`, 'success');
    if (btn) btn.innerHTML = '<i class="fas fa-check me-2"></i>Borrowed (manual)';
}

// Human-readable Libby error from a failed borrow/hold (#4): OverDrive/engine statuses
// aren't always JSON, so map by status when there's no useful detail.
function libbyErrMsg(e, action) {
    const st = e && e.response && e.response.status;
    const data = e && e.response && e.response.data;
    const detail = data && (data.detail || data.error || data.message);
    if (typeof detail === 'string' && detail.trim()) return detail;
    if (st === 409) return `Already borrowed on this card (or a loan/hold conflict) — check your Libby loans.`;
    if (st === 403) return `The library rejected this ${action}. The card may need website credentials in the Libby panel, or the title isn’t lendable to it.`;
    if (st === 404) return `That title isn’t available at the selected library right now.`;
    // A 5xx with NO detail is almost always a gateway timeout on the slow OverDrive
    // fulfill path (up to a few minutes) — the borrow may well have gone through, or
    // failed on the card's saved credentials. Don't call it an "engine outage" (#185).
    if (st >= 502 && st <= 504) return `This ${action} is taking longer than expected or the connection timed out — check your Loans (it may have gone through). If it keeps failing, re-check this card’s saved credentials in the Libby panel.`;
    return `Couldn’t complete the ${action}. Please try again.`;
}

async function libbyPlaceHold() {
    const c = libbyActive; if (!c) return;
    const cardId = _libbySelectedCard();
    if (!cardId) { showToast('No library card available.', 'warning'); return; }
    const btn = document.getElementById('libbyHoldBtn');
    const media = (c.mediaType || (c._row && c._row.type)) === 'audiobook' ? 'audiobook' : 'ebook';
    if (btn && !btn.dataset.sure && _libbyOwnsFmt(c, media)) {   // #548
        btn.dataset.sure = '1';
        btn.className = 'btn btn-sm btn-outline-warning';
        btn.innerHTML = `<i class="fas fa-triangle-exclamation me-2"></i>You already have this ${media}. Hold anyway?`;
        return;
    }
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Placing hold…'; }
    try {
        await GreatReads.apiCall('/libby/holds/place', { method: 'POST', data: { title_id: _libbyTitleIdFor(cardId), card_id: cardId, ...(_libbyOwnsFmt(c, media) ? { keep: true } : {}) }, silent: true });
        showToast('Hold placed.', 'success');
        if (btn) btn.innerHTML = '<i class="fas fa-check me-2"></i>On hold';
        grLibbyAddWishlist(c, true);   // #170: anything on hold is also on the Wishlist
    } catch (e) {
        showToast(libbyErrMsg(e, 'hold'), 'danger');
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fas fa-clock me-2"></i>Place hold'; }
    }
}

// Add-to-Wishlist for a Libby card (#170): find-or-create an unowned DB record.
async function grLibbyAddWishlist(c, silent) {
    if (!c || !c.title) return;
    const btn = document.getElementById('libbyWishBtn');
    if (btn && !silent) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Adding…'; }
    let r;
    try {
        r = await GreatReads.apiCall('/libby/wishlist-add', { method: 'POST', silent: true, data: {
            title: c.title, author: c.author || '', series: c.series || '',
            series_number: c.series_number, cover_url: c.cover_url || (c._row && c._row.cover) || '',
        } });
    } catch (e) { if (!silent) { showToast('Couldn’t add to Wishlist.', 'danger'); if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fas fa-bookmark me-2"></i>Add to Wishlist'; } } return; }
    if (!silent) showToast(r.created ? `Added “${c.title}” to your Wishlist.` : `“${c.title}” is already in your library.`, r.created ? 'success' : 'info');
    if (btn) { btn.disabled = true; btn.innerHTML = `<i class="fas fa-check me-2"></i>${r.created ? 'On your Wishlist' : 'Already in library'}`; }
    return r;
}
