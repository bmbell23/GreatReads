"""Paper page <-> ebook text position (#502).

A paper page and an ebook position are lined up through fixed points: chapter start
pages the reader types in, and start pages confirmed after an ebook or audiobook session.
Between points the shape comes from the printed page numbers inside the EPUB when it has
them (often another printing, so only the shape is used), else from text length.

Every position here is a TEXT fraction: the share of the book's characters before that
spot. It is what the reader saves as `textFrac` and the axis MediaForge's audio maps use.
The reader's older `align:<id>` maps use paragraph counts instead, so their points are
moved onto this axis by chapter title (see `audio_points`), never mixed in as they are.

Stored per GreatReads book id in the app key/value table:
  paper-src:<id>  what the EPUB says: chapters and printed page numbers (rebuildable)
  paper-pts:<id>  the reader's points, and whether they skipped the setup
"""
import functools
import io
import posixpath
import re
import time
import zipfile
from bisect import bisect_left, bisect_right
from html.parser import HTMLParser
from urllib.parse import unquote
from xml.etree import ElementTree

SRC_VERSION = 1
MIN_CHAPTERS = 3        # fewer entries than this can't be lined up
LEARN_GAP = 0.02        # a learned point this close to another replaces it
MAX_LEARNED = 40

_PART = re.compile(r'^(part|book|volume|vol|act|section)\b', re.I)
_CHAPTERISH = re.compile(r'^(chapter|prologue|epilogue|\d+|[ivxlc]+)\b', re.I)
_NOT_STORY = re.compile(
    r'^(cover|(half[- ]?)?title( page)?|copyright|dedication|(table of )?contents|toc|maps?|'
    r'epigraphs?|acknowledge?ments?|about\b|also (by|available)|(other )?books by|by the same|'
    r'praise|newsletter|imprint|foreword|introduction|author|note on|a note|glossary|appendi|'
    r'index|bibliography|notes|footnotes|endnotes|credits|colophon|excerpt|preview|sneak|'
    r'a preview|teaser|reading group|discussion|questions|dramatis|cast of|landmarks|'
    r'start reading|begin reading|advert|discover more|extras?|meet the)', re.I)
_OTHER_BOOK = re.compile(r'\b(excerpt|preview|sneak peek|bonus)\b', re.I)


# ── Reading the EPUB ─────────────────────────────────────────────────────────
class _Text(HTMLParser):
    """Characters in <body>, counted as the reader counts them, with element ids."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.n, self.ids, self.pages, self.text = 0, {}, [], []
        self.in_body, self.skip = False, 0
        self.heads, self.head = [], None      # [position, words] per heading

    def handle_starttag(self, tag, attrs):
        if tag == 'body':
            self.in_body = True
        if tag in ('script', 'style'):
            self.skip += 1
        if tag in ('h1', 'h2', 'h3') and self.in_body:
            self.head = [self.n, '']
            self.heads.append(self.head)
        a = dict(attrs)
        for ref in (a.get('id'), a.get('name') if tag == 'a' else None):
            if ref:
                self.ids.setdefault(ref, self.n)
        label = None
        if 'pagebreak' in (a.get('epub:type') or '') + (a.get('role') or ''):
            label = a.get('title') or a.get('aria-label') or a.get('id') or ''
        elif re.fullmatch(r'(page|pg|p)[_-]?\d+', a.get('id') or '', re.I) and tag in ('a', 'span'):
            label = a['id']
        m = re.search(r'(\d+)\D*$', label or '')
        if m:
            self.pages.append((self.n, int(m[1])))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in ('script', 'style'):
            self.skip -= 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.skip:
            self.skip -= 1
        if tag in ('h1', 'h2', 'h3'):
            self.head = None
        if tag == 'body':
            self.in_body = False

    def handle_data(self, data):
        if self.in_body and not self.skip:
            self.n += len(data)
            self.text.append(data)
            if self.head:
                self.head[1] += data


def _local(el):
    return el.tag.rsplit('}', 1)[-1] if isinstance(el.tag, str) else ''


def _kids(el, name):
    return [c for c in el if _local(c) == name]


def _words(el):
    return ' '.join(''.join(el.itertext()).split())


def _ncx_entries(xml, base):
    """[(depth, title, path, fragment)] and [(page number, path, fragment)] from an NCX."""
    toc, pages = [], []

    def label_src(p):
        label = next((_words(x) for x in _kids(p, 'navLabel')), '')
        src = next((x.get('src') or '' for x in _kids(p, 'content')), '')
        return label, *_target(src, base)

    def walk(el, depth):
        for p in _kids(el, 'navPoint'):
            toc.append((depth, *label_src(p)))
            walk(p, depth + 1)
    root = ElementTree.fromstring(xml)
    for el in root.iter():
        if _local(el) == 'navMap':
            walk(el, 0)
        elif _local(el) == 'pageTarget':
            label, path, frag = label_src(el)
            if label.isdigit():
                pages.append((int(label), path, frag))
    return toc, pages


def _nav_entries(xml, base):
    """The same two lists from an EPUB 3 navigation document."""
    toc, pages = [], []

    def walk(ol, depth):
        for li in _kids(ol, 'li'):
            head = next((c for c in li if _local(c) in ('a', 'span')), None)
            if head is not None:
                toc.append((depth, _words(head), *_target(head.get('href') or '', base)))
            for sub in _kids(li, 'ol'):
                walk(sub, depth + 1)
    for nav in ElementTree.fromstring(xml).iter():
        if _local(nav) != 'nav':
            continue
        kind = next((v for k, v in nav.attrib.items() if k.rsplit('}', 1)[-1] == 'type'), '')
        if kind == 'toc':
            for ol in _kids(nav, 'ol'):
                walk(ol, 0)
        elif kind == 'page-list':
            for a in nav.iter():
                if _local(a) == 'a' and _words(a).isdigit():
                    pages.append((int(_words(a)), *_target(a.get('href') or '', base)))
    return toc, pages


def _target(href, base):
    path, _, frag = href.partition('#')
    return (posixpath.normpath(posixpath.join(base, unquote(path))) if path else ''), unquote(frag)


def _rising(pairs):
    """The longest run of (position, page) pairs that only ever goes up."""
    tails, prev, idx = [], [], []
    pairs = sorted(set(pairs))
    for i, (_, page) in enumerate(pairs):
        k = bisect_left(tails, page)
        if k == len(tails):
            tails.append(page); idx.append(i)
        else:
            tails[k] = page; idx[k] = i
        prev.append(idx[k - 1] if k else -1)
    out, i = [], idx[-1] if idx else -1
    while i >= 0:
        out.append(pairs[i])
        i = prev[i]
    out.reverse()
    dedup = []
    for at, page in out:
        if not dedup or at > dedup[-1][0]:
            dedup.append((at, page))
    return dedup


def _with_parts(toc):
    """[(part, title, path, frag, has_children)]. The part is the enclosing contents
    entry or, in a flat list, the last "Part Two"-style row at the same level."""
    out, above, flat = [], [], {}
    for i, (depth, title, path, frag) in enumerate(toc):
        del above[depth:]
        flat = {d: t for d, t in flat.items() if d <= depth}
        parent = [t for t in above if t]
        nested = i + 1 < len(toc) and toc[i + 1][0] > depth
        is_part = bool(_PART.match(title))
        if is_part:
            flat.pop(depth, None)
        part = ' › '.join(parent + ([flat[depth]] if depth in flat else []))
        out.append((part, title, path, frag, nested or is_part))
        if is_part and not nested:
            flat[depth] = title
        while len(above) < depth:
            above.append('')
        above.append(title)
    return out


def read_epub(data):
    """{'chapters': [{part, title, tf, head, opens}], 'pages': [[tf, n]]} for EPUB bytes."""
    z = zipfile.ZipFile(io.BytesIO(data))
    names = {n.lower(): n for n in z.namelist()}

    def read(path):
        return z.read(names[path.lower()])
    container = ElementTree.fromstring(read('META-INF/container.xml'))
    opf_path = next(e.get('full-path') for e in container.iter() if _local(e) == 'rootfile')
    base, opf = posixpath.dirname(opf_path), ElementTree.fromstring(read(opf_path))
    items = {e.get('id'): e for e in opf.iter() if _local(e) == 'item'}

    docs, total = {}, 0
    for ref in (e.get('idref') for e in opf.iter() if _local(e) == 'itemref'):
        path = _target(items[ref].get('href'), base)[0] if ref in items else ''
        if path.lower() not in names or path in docs:
            continue
        t = _Text()
        t.feed(read(path).decode('utf-8', 'replace'))
        t.close()
        docs[path] = (total, t)
        total += t.n
    if not total:
        return {'v': SRC_VERSION, 'chapters': [], 'pages': []}

    def at(path, frag):
        if path not in docs:
            return None
        start, t = docs[path]
        return start + t.ids.get(frag, 0)

    # The contents files the manifest names; when those are missing or empty (sloppy or
    # repaired EPUBs), any others in the archive.
    named = [_target(e.get('href') or '', base)[0] for e in items.values()
             if 'nav' in (e.get('properties') or '').split() or (e.get('href') or '').endswith('.ncx')]
    others = [n for n in z.namelist() if n not in named
              and re.search(r'(\.ncx|nav[^/]*\.x?html)$', n, re.I)]
    toc, listed = [], []
    for path in named + others:
        if path in others and len(toc) >= MIN_CHAPTERS:
            break
        try:
            found, pages = (_ncx_entries if path.lower().endswith('.ncx') else _nav_entries)(
                read(path), posixpath.dirname(path))
        except (ElementTree.ParseError, KeyError):
            continue
        found = [f for f in found if at(f[2], f[3]) is not None]
        toc = found if len(found) > len(toc) else toc
        listed = pages if len(pages) > len(listed) else listed

    chapters = _story_entries(_with_parts(toc), at)
    if len(chapters) < MIN_CHAPTERS:        # no useful contents list: use the headings
        spots = {}
        for start, t in docs.values():
            for n, words in t.heads[:1]:
                if words.strip():
                    spots[start + n] = ' '.join(words.split())[:80]
        chapters = _story_entries([('', title, pos, '', False) for pos, title in spots.items()],
                                  lambda pos, _: pos)
    for c in chapters:
        pos = c['tf']
        start, t = next(d for d in docs.values() if d[0] <= pos < d[0] + max(1, d[1].n))
        c['opens'] = _opening_words(' '.join(''.join(t.text)[pos - start:pos - start + 400].split()),
                                    c['title'])
        c['tf'] = pos / total
    inline = [(start + n, page) for start, t in docs.values() for n, page in t.pages]
    from_list = [(at(p, f), n) for n, p, f in listed if at(p, f) is not None]
    pages = max(_rising(inline), _rising(from_list), key=len)
    return {'v': SRC_VERSION, 'chapters': chapters,
            'pages': [[p / total, n] for p, n in pages] if len(pages) >= 20 else []}


def _story_entries(entries, at):
    """Contents entries that belong to the story, in reading order. `tf` is still a
    character position here."""
    out = [{'part': part, 'title': title, 'tf': at(path, frag), 'head': head}
           for part, title, path, frag, head in entries
           if title and not _NOT_STORY.match(title) and not _OTHER_BOOK.search(f'{part} {title}')]
    return sorted(out, key=lambda c: c['tf'])


def _opening_words(text, title):
    """The first few words of a chapter, without its own heading."""
    text = re.sub(r'^(%s|chapter\b|\W|\d+\b)+' % re.escape(title), '', text, flags=re.I)
    return ' '.join(text.split()[:8])


# ── The curve ────────────────────────────────────────────────────────────────
def _interp(x, pairs):
    """y at x over (x, y) pairs sorted by x; clamped at both ends."""
    if x <= pairs[0][0]:
        return pairs[0][1]
    if x >= pairs[-1][0]:
        return pairs[-1][1]
    i = bisect_right([p[0] for p in pairs], x)
    (x0, y0), (x1, y1) = pairs[i - 1], pairs[i]
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def usable_points(points, page_count):
    """(tf, page) points that agree with each other: typed-in chapters first, then learned
    pages newest first. A point that would make the pages run backwards is left out."""
    kept = []
    mine = [p for p in points or [] if p.get('of') == page_count]
    for p in sorted(mine, key=lambda p: (p['src'] != 'chapter', -p.get('ts', 0))):
        tf, page = p['tf'], p['page']
        if not (0 < tf < 1 and 0 < page < page_count):
            continue
        if p['src'] != 'chapter' and any(abs(tf - t) < LEARN_GAP for t, _ in kept):
            continue
        if all((tf - t) * (page - q) > 0 for t, q in kept):
            kept.append((tf, page))
    return sorted(kept)


def build_curve(src, points, page_count):
    """[(tf, page)] rising from (0, 0) to (1, page_count), or None when nothing is known
    about this book beyond its length (callers keep the plain percentage)."""
    if not page_count:
        return None
    marks = [(tf, n) for tf, n in (src or {}).get('pages') or [] if 0 < tf < 1]
    pts = usable_points(points, page_count)
    if not marks and not pts:
        return None
    if marks:       # printed numbers of some edition: only their spacing is used
        step = (marks[-1][1] - marks[0][1]) / (marks[-1][0] - marks[0][0])
        shape = [(0.0, marks[0][1] - step * marks[0][0]), *marks,
                 (1.0, marks[-1][1] + step * (1 - marks[-1][0]))]
    else:
        shape = [(0.0, 0.0), (1.0, 1.0)]
    fixed = [(0.0, 0.0), *pts, (1.0, float(page_count))]
    out = [fixed[0]]
    for (t0, p0), (t1, p1) in zip(fixed, fixed[1:]):
        s0, s1 = _interp(t0, shape), _interp(t1, shape)
        for t, s in shape:
            if t0 < t < t1 and s0 < s < s1:
                out.append((t, p0 + (p1 - p0) * (s - s0) / (s1 - s0)))
        out.append((t1, p1))
    return [p for i, p in enumerate(out) if not i or p[1] > out[i - 1][1]]


def page_at(curve, tf):
    return _interp(tf, curve)


def text_at(curve, page):
    return _interp(page, [(p, t) for t, p in curve])


def pick_chapters(chapters):
    """Indexes of three chapters to ask about: near the start, middle and end. Skips part
    headings, and prefers proper chapters whose name can't be mistaken for another's."""
    names = [(c['part'], c['title'].lower()) for c in chapters]
    pool = [i for i, c in enumerate(chapters) if not c['head']]
    for better in ([i for i in pool if _CHAPTERISH.match(chapters[i]['title'])],
                   [i for i in pool if names.count(names[i]) == 1]):
        better = [i for i in better if i in pool]
        if len(better) >= MIN_CHAPTERS:
            pool = better
    if len(pool) < MIN_CHAPTERS:
        pool = list(range(len(chapters)))
    if len(pool) < MIN_CHAPTERS:
        return []
    # The last tenth of a file is often another book's sample chapters, so stop short of it.
    last = min(pool[2:], key=lambda i: abs(chapters[i]['tf'] - 0.88))
    middle = [i for i in pool if pool[0] < i < last]
    mid = (chapters[pool[0]]['tf'] + chapters[last]['tf']) / 2
    return [pool[0], min(middle, key=lambda i: abs(chapters[i]['tf'] - mid)), last]


# ── Storage and lookups ──────────────────────────────────────────────────────
def _api():
    from .. import ereader_api      # imports the app's services; loaded on first use
    return ereader_api


def _never_raises(default):
    """The map only improves a guess: a failure here must never lose a save or block reading."""
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*a, **k):
            try:
                return fn(*a, **k)
            except Exception as e:
                print(f'paper map: {fn.__name__} failed: {e}')
                return default
        return inner
    return wrap


def _book_row(bid):
    conn = _api()._gr_db()
    try:
        return conn.execute(
            "SELECT b.page_count, (SELECT external_id FROM external_imports e WHERE e.book_id=b.id "
            "AND e.source='calibre' LIMIT 1) AS cal FROM books b WHERE b.id=?", (bid,)).fetchone()
    finally:
        conn.close()


def saved(bid):
    """The reader's own {'points': [...], 'skipped': bool} for a book."""
    got = _api()._kv_get(f'paper-pts:{bid}')
    return got if isinstance(got, dict) else {'points': []}


def _source(bid, calibre_id=None):
    """What the EPUB says. Cached; pass `calibre_id` to read the file when it isn't.
    None when unknown (never read, or Calibre didn't answer)."""
    api = _api()
    got = api._kv_get(f'paper-src:{bid}')
    if isinstance(got, dict) and got.get('v') == SRC_VERSION:
        return got
    if not calibre_id:
        return None
    r = api.requests.get(f'{api.CALIBRE_URL}/get/epub/{calibre_id}/{api.CALIBRE_LIBRARY}', timeout=20)
    if r.status_code == 404:
        src = {'v': SRC_VERSION, 'chapters': [], 'pages': []}       # no EPUB of this one
    else:
        r.raise_for_status()
        src = read_epub(r.content)
    api._kv_set(f'paper-src:{bid}', src)
    return src


@_never_raises(None)
def curve_for(bid):
    """The book's curve from what is already stored (never fetches), or None."""
    row = _book_row(bid)
    return build_curve(_source(bid), saved(bid)['points'], row['page_count']) if row else None


@_never_raises(False)
def wants_setup(bid):
    """True when the reader should be offered the chapter questions before a sitting."""
    row, mine = _book_row(bid), saved(bid)
    if not row or not row['cal'] or not row['page_count'] or mine.get('skipped'):
        return False
    if any(p['src'] == 'chapter' and p.get('of') == row['page_count'] for p in mine['points']):
        return False
    src = _source(bid)
    return src is None or len(pick_chapters(src['chapters'])) > 0


def setup(bid):
    """Everything the setup screen shows, reading the EPUB if needed."""
    row = _book_row(bid)
    src = _source(bid, row['cal']) if row and row['page_count'] else None
    if not src or not pick_chapters(src['chapters']):
        return {'available': False}
    total, points = row['page_count'], saved(bid)['points']
    curve = build_curve(src, points, total) or [(0.0, 0.0), (1.0, float(total))]
    typed = {p['i']: p['page'] for p in points if p['src'] == 'chapter' and p.get('of') == total}
    return {'available': True, 'total': total, 'picks': pick_chapters(src['chapters']),
            'saved': [{'i': i, 'page': p} for i, p in sorted(typed.items())],
            'chapters': [{'part': c['part'], 'title': c['title'], 'opens': c['opens'],
                          'guess': round(page_at(curve, c['tf']))} for c in src['chapters']]}


def save_chapters(bid, answers):
    """Store chapter start pages [{i, page}], replacing the ones there. Raises ValueError
    with a message for the reader when they can't be right."""
    row, src = _book_row(bid), _source(bid)
    if not row or not src:
        raise ValueError('Open the chapter list first')
    total, chapters, new = row['page_count'], src['chapters'], []
    for a in sorted(answers, key=lambda a: a['i']):
        if not 0 <= a['i'] < len(chapters):
            raise ValueError('That chapter is not in this book')
        c, page = chapters[a['i']], a['page']
        if not 0 < page < total:
            raise ValueError(f'Pages run from 1 to {total - 1}')
        if new and new[-1]['tf'] < c['tf'] and new[-1]['page'] >= page:
            raise ValueError(f"{_name(c)} comes after {_name(chapters[new[-1]['i']])}, "
                             f"so it can't start on page {page}")
        new.append({'src': 'chapter', 'i': a['i'], 'tf': c['tf'], 'page': page, 'of': total,
                    'ts': int(time.time())})
    learned = [p for p in saved(bid)['points'] if p['src'] != 'chapter']
    _api()._kv_set(f'paper-pts:{bid}', {'points': new + learned, 'skipped': not new})


def _name(c):
    return f"{c['part']}, {c['title']}" if c['part'] else c['title']


def skip(bid):
    _api()._kv_set(f'paper-pts:{bid}', {**saved(bid), 'skipped': True})


@_never_raises(False)
def learn(bid, tf, page):
    """Remember that the reader opened the paper copy at `page` right after leaving another
    format at `tf`. Ignored when it is too far off to be the same spot."""
    row = _book_row(bid)
    total = (row or {'page_count': 0})['page_count'] or 0
    if not (0 < tf < 1 and 0 < page < total):
        return False
    mine = saved(bid)
    curve = build_curve(_source(bid), mine['points'], total) or [(0.0, 0.0), (1.0, float(total))]
    if abs(page_at(curve, tf) - page) > max(10, total * 0.04):
        return False
    old = [p for p in mine['points'] if p['src'] == 'chapter' or abs(p['tf'] - tf) >= LEARN_GAP]
    new = {'src': 'start', 'tf': tf, 'page': page, 'of': total, 'ts': int(time.time())}
    chapters = [p for p in old if p['src'] == 'chapter']
    starts = [p for p in old if p['src'] != 'chapter'][-(MAX_LEARNED - 1):]
    _api()._kv_set(f'paper-pts:{bid}', {**mine, 'points': chapters + starts + [new]})
    return True


@_never_raises(None)
def audio_points(bid):
    """[{ef, af}] between this book's text and its audiobook, or None. MediaForge's map is
    already on the text axis; the reader's own is moved onto it by chapter title."""
    api = _api()
    direct = api._mediaforge_align_map(api._abs_id_for_book(bid))
    if direct:
        return direct
    amap, src = api._kv_get(f'align:{bid}'), _source(bid)
    if not isinstance(amap, list) or not src:
        return None
    titles = [api._norm_chapter_title(c['title']) for c in src['chapters']]
    where = {t: c['tf'] for t, c in zip(titles, src['chapters']) if titles.count(t) == 1}
    pts = [{'ef': where[t], 'af': m['af']} for m in amap
           if (t := api._norm_chapter_title(m.get('title'))) in where]
    pts = [p for i, p in enumerate(pts) if not i or p['ef'] > pts[i - 1]['ef']]
    return pts if len(pts) >= 2 else None


@_never_raises(None)
def text_position(bid, item):
    """Text fraction of a saved progress record, whichever format wrote it, or None."""
    api = _api()
    if api._valid_frac(item.get('textFrac')):
        return float(item['textFrac'])
    if item.get('mediaType') == 'audiobook':
        pos, dur = item.get('position'), item.get('duration')
        af = pos / dur if pos is not None and dur else item.get('progress')
        pts = audio_points(bid)
        return api._amap_interp(af, pts, 'af', 'ef') if pts and af is not None else None
    return None
