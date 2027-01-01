// #554: each library's loans and holds as bars, warnings that open their fix, and the
// sheet that moves a library's holds elsewhere. Used by the Holds and Loans shelves in
// books.html; card details (_libbyCardInfo) and hold calls come from libby_check.js.

const _lbNum = v => (v == null || v === '' || isNaN(v) ? null : Number(v));
const _lbName = c => c.cardLabel || c.name || 'Library';
// What stops this card working, or null. A missing website login only stops ebooks.
function _lbProblem(c) {
    if (c.card_expired) return 'Card expired';
    if (c.auth_error) return c.auth_error.reason === 'expired' ? 'Card expired' : 'Sign-in failed';
    return c.hasCredentials === false ? 'No login saved' : null;
}
const _lbDead = c => !!(c.card_expired || c.auth_error);
// On the Holds shelf the list on screen is fresher than the card's own count.
const _lbHolds = c => (shelfStatus === 'holds' && _lhHolds.length
    ? _lhHolds.filter(h => String(h.cardId) === String(c.cardId)).length : _lbNum(c.holds) || 0);

function _lbBar(label, used, limit) {
    const pct = limit ? Math.min(100, Math.round(100 * used / limit)) : 0;
    const left = limit == null ? null : Math.max(0, limit - used);
    const color = left === 0 ? 'bg-danger' : left != null && (left <= 1 || pct >= 75) ? 'bg-warning' : 'bg-success';
    return `<div class="flex-fill" style="min-width:0;flex-basis:0;">
        <div class="d-flex justify-content-between small"><span>${label} <strong>${used}</strong>${limit != null ? ` of ${limit}` : ''}</span>
            <span class="text-muted">${left == null ? '' : left ? `${left} free` : 'Full'}</span></div>
        <div class="progress" style="height:8px;" role="progressbar" aria-label="${label}" aria-valuenow="${used}" aria-valuemin="0" aria-valuemax="${limit != null ? limit : used}">
            <div class="progress-bar ${color}" style="width:${pct}%"></div></div></div>`;
}
function libbyBarsHtml() {
    const rows = [..._libbyCardInfo.values()].map(c => {
        const holds = _lbHolds(c), loans = _lbNum(c.loans) || 0;
        const hl = _lbNum(c.holdLimit), ll = _lbNum(c.loanLimit);
        return { c, holds, loans, hl, ll, full: Math.max(hl ? holds / hl : 0, ll ? loans / ll : 0),
            problem: _lbProblem(c), tight: hl != null && holds > 0 && hl - holds <= 1 };
    }).sort((a, b) => (b.holds && _lbDead(b.c) ? 1 : 0) - (a.holds && _lbDead(a.c) ? 1 : 0) || b.full - a.full);
    if (!rows.length) return _libbyHarvestCards ? '<div class="small text-muted mb-3">Couldn’t load your libraries’ limits. Reload to try again.</div>' : '';
    const tile = r => `<div class="col-12 col-md-6 col-xl-4"><button type="button" class="btn w-100 h-100 text-start border rounded p-2 libby-bar"
            data-card="${esc(String(r.c.cardId))}" onclick="libbyLibrarySheet(this.dataset.card)">
        <div class="d-flex justify-content-between align-items-center gap-2 mb-1"><span class="small fw-semibold text-truncate">${esc(_lbName(r.c))}</span>
            <span class="text-nowrap small">${r.problem ? `<span class="badge ${_lbDead(r.c) ? 'bg-danger' : 'bg-secondary'}">${r.problem}</span> ` : ''}${
            r.holds && _lbDead(r.c) ? 'Fix' : r.tight ? 'Free up holds' : ''}<i class="fas fa-chevron-right ms-1 text-muted"></i></span></div>
        <div class="d-flex gap-3">${_lbBar('Loans', r.loans, r.ll)}${_lbBar('Holds', r.holds, r.hl)}</div></button></div>`;
    const used = rows.filter(r => r.holds || r.loans), idle = rows.filter(r => !r.holds && !r.loans);
    return `<div class="row g-2 mb-2">${used.map(tile).join('')}</div>`
        + (idle.length ? `<details class="small mb-3"${_lbIdleOpen ? ' open' : ''} ontoggle="_lbIdleOpen=this.open"><summary class="text-muted">${idle.length} more ${idle.length === 1 ? 'library' : 'libraries'} with nothing on ${idle.length === 1 ? 'it' : 'them'}</summary>
            <div class="row g-2 mt-1">${idle.map(tile).join('')}</div></details>` : '');
}
let _lbIdleOpen = false;

// ── Warnings ────────────────────────────────────────────────────────────────
// Keys come from loan_reconcile_service.find_problems: card:<card>:<why>, or
// <kind>:<title>|<card> for a hold (dupe, audio, parked) or a loan (loan, return).
function _lbNeed(i) {
    const k = String(i.key || ''), kind = k.split(':')[0];
    if (kind === 'card') return { kind, card: k.split(':')[1] };
    const m = k.match(/([^:|]+)\|([^:|]+)(?::soon)?$/);
    if (m && k.startsWith('loan:card:')) return { kind: 'card', card: m[2] };   // the card is what needs fixing
    return m ? { kind, card: m[2], item: `${m[1]}|${m[2]}`, shelf: kind === 'loan' || kind === 'return' ? 'loans' : 'holds' } : { kind };
}
function libbyNeedsHtml() {
    const items = _lhNeeds.map(i => ({ i, n: _lbNeed(i) })).filter(({ n }) => {   // drop a card he has since fixed
        const c = n.kind === 'card' && _libbyCardInfo.get(n.card);
        return !c || _lbProblem(c);
    });
    if (!items.length) return '';
    return `<div class="alert alert-warning py-2 small"><div class="fw-semibold mb-1"><i class="fas fa-hand me-1"></i>Needs you (${items.length})</div>
        ${items.map(({ i, n }) => {
            const text = `<strong>${esc(i.title || 'A book')}</strong>: ${esc(i.text || '')}`;
            const go = n.kind === 'card' ? 'Fix' : n.shelf === 'loans' ? 'Show loan' : n.shelf ? 'Show hold' : '';
            return !go ? `<div>${text}</div>` : `<button type="button" class="btn btn-sm w-100 text-start text-reset d-flex align-items-center gap-2 px-0 libby-need"
                data-key="${esc(i.key)}" onclick="libbyNeedGo(this.dataset.key)"><span class="flex-fill">${text}</span>
                <span class="text-nowrap fw-semibold">${go}<i class="fas fa-chevron-right ms-1"></i></span></button>`;
        }).join('')}</div>`;
}
function libbyNeedGo(key) {
    const n = _lbNeed({ key });
    if (n.kind === 'card') return libbyLibrarySheet(n.card);
    _lbJump = n.item;
    _lhFilter = null;
    if (shelfStatus !== n.shelf) return setStatus(n.shelf);   // the jump happens once it has loaded
    if (n.shelf === 'holds') renderLibbyHolds(); else libbyJump();
}
let _lbJump = null;     // the hold / loan to show once its card is on the page
function libbyJump() {
    if (!_lbJump) return;
    const el = [...document.querySelectorAll('#booksGrid [data-lh]')].find(x => x.dataset.lh === _lbJump);
    if (!el) return;
    _lbJump = null;
    el.scrollIntoView({ block: 'center' });
    const box = el.querySelector('.card');
    box.style.outline = '3px solid var(--bs-warning)';
    setTimeout(() => { box.style.outline = ''; }, 4000);
}

// ── One library: what's wrong with its card, and where its holds could go ───
let _lbCard = null, _lbSheetHolds = [], _lbBusy = false, _lbAsk = null, _lbNote = '', _lbGen = 0;
let _lbStale = false;      // the last re-read failed: what's shown may be wrong, so nothing can be changed
const _lbOptions = new Map();      // hold key → other libraries' rows, or 'error'
const _lbHoldKey = h => `${h.id}|${h.cardId}`;
function _lbModal() {
    let el = document.getElementById('libbyLibraryModal');
    if (!el) {
        document.body.insertAdjacentHTML('beforeend', `<div class="modal fade" id="libbyLibraryModal" tabindex="-1" aria-labelledby="libbyLibraryTitle">
            <div class="modal-dialog modal-dialog-scrollable"><div class="modal-content"><div class="modal-header">
            <h5 class="modal-title" id="libbyLibraryTitle"></h5><button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button></div>
            <div class="modal-body"></div></div></div></div>`);
        el = document.getElementById('libbyLibraryModal');
        el.addEventListener('hidden.bs.modal', () => { _lbGen++; _lbCard = null; });
    }
    return el;
}
// Close the sheet, then open what comes next: two pop-ups at once fight over the page.
function _lbThen(fn) {
    const el = _lbModal();
    el.addEventListener('hidden.bs.modal', fn, { once: true });
    bootstrap.Modal.getOrCreateInstance(el).hide();
}
async function libbyLibrarySheet(cardId) {
    const gen = ++_lbGen;
    _lbCard = String(cardId); _lbAsk = null; _lbNote = ''; _lbSheetHolds = null; _lbStale = false;
    _lbOptions.clear();
    _lbDraw();
    bootstrap.Modal.getOrCreateInstance(_lbModal()).show();
    await _lbReload();
    if (gen !== _lbGen || !_lbSheetHolds) return;
    // Each search asks every library and takes a few seconds: three at a time, shown as they land.
    const queue = _lbSheetHolds.filter(h => !h.isAvailable);
    const worker = async () => {
        for (let h; gen === _lbGen && (h = queue.shift());) {
            let rows;
            try {
                const q = encodeURIComponent(`${h.title || ''} ${h.author || ''}`.trim());
                const r = await GreatReads.apiCall(`/libby/search?q=${q}&library=all&page=1&per_page=10`, { silent: true });
                // Only this very edition: the same title is often a summary or a translation.
                const seen = new Set();
                rows = (r.results || []).flatMap(x => ((x.formats || {})[h.holdType || 'ebook'] || {}).libraries || [])
                    .filter(l => String(l.titleId) === String(h.id) && !seen.has(String(l.cardId)) && seen.add(String(l.cardId)));
            } catch (e) { rows = 'error'; }
            if (gen !== _lbGen) return;
            _lbOptions.set(_lbHoldKey(h), rows);
            _lbDraw();
        }
    };
    await Promise.all([worker(), worker(), worker()]);
}
async function _lbReload() {
    const card = _lbCard;
    const [r] = await Promise.all([GreatReads.apiCall('/libby/holds', { silent: true }).catch(() => null), libbyLoadHarvestCards(true)]);
    if (card !== _lbCard) return;
    if (r && Array.isArray(r.holds)) {
        _lbAll = r.holds;
        _lbSheetHolds = r.holds.filter(h => String(h.cardId) === card);
        _lbStale = false;
    } else if (_lbSheetHolds) _lbStale = true;
    else _lbNote = 'Couldn’t load your holds. Close this and try again.';
    _lbDraw();
}
let _lbAll = [];
// Another card holding the very same edition: one of the two has to go before it can move.
const _lbTwin = h => _lbAll.find(x => String(x.id) === String(h.id) && String(x.cardId) !== String(h.cardId));
// Cards that could take this hold: working, able to download this format, with a free
// slot, and not already holding it. Shortest wait first.
function _lbTargets(h) {
    const rows = _lbOptions.get(_lbHoldKey(h));
    if (!Array.isArray(rows)) return [];
    return rows.filter(l => {
        const id = String(l.cardId), c = _libbyCardInfo.get(id);
        if (!c || id === String(h.cardId) || _lbDead(c)) return false;
        if (!(h.holdType === 'audiobook' ? c.can_harvest : c.hasCredentials)) return false;
        const limit = _lbNum(c.holdLimit);
        return l.isAvailable || (limit != null && _lbAll.filter(x => String(x.cardId) === id).length < limit);
    }).sort((a, b) => (b.isAvailable ? 1 : 0) - (a.isAvailable ? 1 : 0) || _libbyWaitDays(a) - _libbyWaitDays(b)).slice(0, 3);
}
function _lbHoldHtml(h) {
    const k = _lbHoldKey(h), rows = _lbOptions.get(k), dis = _lbBusy || _lbStale ? ' disabled' : '', twin = _lbTwin(h);
    const asking = _lbAsk && _lbAsk.k === k ? _lbAsk : null;
    const targets = _lbTargets(h), now = _lbNum(h.estimatedWaitDays);
    const moves = h.isAvailable ? '<span class="text-success fw-semibold">Ready to borrow: use its card on the Holds page.</span>'
        : twin ? `<span class="text-warning">Also on hold at ${esc(_lbName(_libbyCardInfo.get(String(twin.cardId)) || { name: twin.libraryName }))}. Cancel the one you don’t want.</span>`
        : asking && asking.to ? `<span class="me-2">Move to ${esc(_lbName(_libbyCardInfo.get(asking.to) || {}))}? You lose your place in line here.</span>
            <button class="btn btn-sm btn-primary py-0"${dis} data-k="${esc(k)}" data-to="${esc(asking.to)}" onclick="libbySheetMove(this.dataset.k,this.dataset.to)">Move it</button>
            <button class="btn btn-sm btn-outline-secondary py-0 ms-1"${dis} onclick="_lbAskFor(null)">Keep it here</button>`
        : rows === undefined ? '<span class="text-muted"><span class="spinner-border spinner-border-sm me-1"></span>Checking other libraries…</span>'
        : rows === 'error' ? '<span class="text-danger">Couldn’t check other libraries.</span>'
        : !targets.length ? '<span class="text-muted">No other library can take this one.</span>'
        : targets.map(l => {
            const name = esc(_lbName(_libbyCardInfo.get(String(l.cardId)))), wait = _lbNum(l.estimatedWaitDays);
            if (l.isAvailable) return `<button class="btn btn-sm btn-success me-1 mb-1"${dis} data-k="${esc(k)}" onclick="libbySheetCompare(this.dataset.k)"><i class="fas fa-bolt me-1"></i>Available now at ${name}</button>`;
            const good = wait != null && now != null && wait <= now;
            return `<button class="btn btn-sm btn-${good ? '' : 'outline-'}primary me-1 mb-1"${dis} data-k="${esc(k)}" data-to="${esc(String(l.cardId))}"
                onclick="_lbAskFor(this.dataset.k,this.dataset.to)"><i class="fas fa-right-left me-1"></i>Move to ${name}${wait != null ? ` (${libbyWaitText(wait)})` : ''}</button>`;
        }).join('');
    const cancel = asking && asking.to ? '' : asking
        ? `<span class="me-2">Lose your place in line?</span><button class="btn btn-sm btn-danger py-0"${dis} data-k="${esc(k)}" onclick="libbySheetCancel(this.dataset.k)">Cancel hold</button>
           <button class="btn btn-sm btn-outline-secondary py-0 ms-1"${dis} onclick="_lbAskFor(null)">Keep it</button>`
        : `<button class="btn btn-sm btn-link text-danger p-0"${dis} data-k="${esc(k)}" onclick="_lbAskFor(this.dataset.k)">Cancel hold</button>`;
    return `<div class="border-top py-2 small libby-sheet-hold"><div class="fw-semibold">${h.holdType === 'audiobook' ? '<i class="fas fa-headphones me-1" style="color:#FF6600;"></i>' : '<i class="fas fa-book me-1" style="color:var(--gr-link);"></i>'}${esc(h.title || '')}</div>
        <div class="text-muted mb-1">${esc(_libbyHoldState(h))}</div><div>${moves}</div><div>${cancel}</div></div>`;
}
// Ask before changing anything: the list shifts as libraries answer, so a tap can land on
// the wrong book. `to` = the card to move to; without it, the question is about cancelling.
function _lbAskFor(k, to) { _lbAsk = k ? { k, to } : null; _lbDraw(); }
function _lbDraw() {
    if (!_lbCard) return;
    const el = _lbModal(), c = _libbyCardInfo.get(_lbCard) || {}, problem = _lbProblem(c), hs = _lbSheetHolds;
    const n = hs ? hs.length : _lbNum(c.holds) || 0, loans = _lbNum(c.loans) || 0;
    document.getElementById('libbyLibraryTitle').textContent = _lbName(c);
    const body = el.querySelector('.modal-body'), top = body.scrollTop;
    body.innerHTML = `<div class="d-flex gap-3 mb-3">${_lbBar('Loans', loans, _lbNum(c.loanLimit))}${_lbBar('Holds', n, _lbNum(c.holdLimit))}</div>
        ${problem ? `<div class="alert alert-${_lbDead(c) ? 'danger' : 'secondary'} py-2 small"><strong>${problem}.</strong> ${_lbDead(c)
            ? 'Nothing can be borrowed here until it’s signed in again. Renew it with the library, then enter the card, or move its holds below.'
            : 'Ebooks can’t download from here until you add the card’s website login.'}
            <div class="mt-2"><button class="btn btn-sm btn-primary" onclick="libbySheetFixCard()"><i class="fas fa-id-card me-1"></i>${_lbDead(c) ? 'Update this card' : 'Add the login'}</button></div></div>` : ''}
        ${loans ? `<div class="small mb-3">${shelfStatus === 'loans' ? '' : `<button class="btn btn-sm btn-outline-secondary me-2" onclick="_lbThen(()=>setStatus('loans'))">Show loans</button>`}<span class="text-muted">To free a loan early, return it on the Loans page.</span></div>` : ''}
        ${_lbNote ? `<div class="alert alert-info py-2 small" role="status">${esc(_lbNote)}</div>` : ''}
        ${_lbStale ? '<div class="alert alert-warning py-2 small">Couldn’t re-read your holds, so this list may be out of date. Close it and open it again before changing anything.</div>' : ''}
        ${!hs ? (_lbNote ? '' : '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span>Loading its holds…</div>')
            : !hs.length ? '<div class="text-muted small">No holds here.</div>'
            : `<div class="small text-muted mb-2">Moving a hold joins the back of the line at the new library. The wait shown is for there.</div>${hs.map(_lbHoldHtml).join('')}`}`;
    body.scrollTop = top;
}
function libbySheetFixCard() { const id = _lbCard; _lbThen(() => openLibby(id)); }
function libbySheetCompare(k) {
    const h = (_lbSheetHolds || []).find(x => _lbHoldKey(x) === k);
    if (h) _lbThen(() => grCheckLibby(encodeURIComponent(h.title || ''), encodeURIComponent(h.author || '')));
}
async function _lbRun(k, fn) {
    const h = (_lbSheetHolds || []).find(x => _lbHoldKey(x) === k);
    if (!h || _lbBusy || _lbStale) return;
    const gen = _lbGen;
    _lbBusy = true; _lbAsk = null; _lbNote = 'Working…';
    _lbDraw();
    try {
        const said = await fn(h);
        if (gen === _lbGen) _lbNote = said;
        else showToast(said, 'info');       // he closed the sheet, or is looking at another library
    }
    finally {
        await _lbReload();      // what Libby really has, whether or not it worked
        _lbBusy = false;
        _lbDraw();
        if (shelfStatus === 'holds' || shelfStatus === 'loans') loadLibbyLoansHolds(shelfStatus, true);
    }
}
// The new hold goes in BEFORE the old one is cancelled, so a failure never costs his place.
function libbySheetMove(k, to) {
    return _lbRun(k, async h => {
        const from = _lbName(_libbyCardInfo.get(String(h.cardId)) || {}), name = _lbName(_libbyCardInfo.get(String(to)) || {});
        try { await _libbyHoldCall('place', h.id, to, h.dupe === 'kept'); }
        catch (e) {     // a slow Libby can take the hold and still time out here, so look before saying no
            const r = await GreatReads.apiCall('/libby/holds', { silent: true }).catch(() => null);
            if (!r || !Array.isArray(r.holds)) return `Couldn’t tell whether “${h.title}” reached ${name}. Your hold at ${from} wasn’t touched.`;
            if (!r.holds.some(x => String(x.id) === String(h.id) && String(x.cardId) === String(to)))
                return `“${h.title}” stayed where it was. ${libbyErrMsg(e, 'hold')}`;
        }
        let extra = '';
        if (h.suspended) {
            try { await _libbyHoldCall('suspend', h.id, to); } catch (e) { extra = ' It was paused before, and now it isn’t.'; }
        }
        try { await _libbyHoldCall('cancel', h.id, h.cardId); }
        catch (e) { return `“${h.title}” is on hold at ${name}, but the old hold at ${from} is still there. ${libbyErrMsg(e, 'cancel')}${extra}`; }
        return `“${h.title}” moved to ${name}.${extra}`;
    });
}
function libbySheetCancel(k) {
    return _lbRun(k, async h => {
        try { await _libbyHoldCall('cancel', h.id, h.cardId); return `Hold on “${h.title}” cancelled.`; }
        catch (e) { return `“${h.title}” is still on hold. ${libbyErrMsg(e, 'cancel')}`; }
    });
}
