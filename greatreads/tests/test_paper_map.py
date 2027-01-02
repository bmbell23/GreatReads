"""#502: paper pages lined up with the ebook through chapter pages and confirmed start pages."""
import io
import zipfile

import pytest
from sqlalchemy import text

from greatreads import ereader_api
from greatreads.database import engine
from greatreads.services import paper_map as pm

from .test_paper_start import sitting
from .test_paper_words import day, reading, save  # noqa: F401


def epub(toc, docs, manifest_ncx=True):
    """toc: [(title, href, children)]; docs: {name: body html}."""
    def nav(rows):
        return ''.join(f'<navPoint><navLabel><text>{t}</text></navLabel><content src="{h}"/>{nav(k)}</navPoint>'
                       for t, h, k in rows)
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as z:
        z.writestr('META-INF/container.xml', '<container><rootfiles><rootfile full-path="O/c.opf"/></rootfiles></container>')
        items = ''.join(f'<item id="{n}" href="{n}" media-type="application/xhtml+xml"/>' for n in docs)
        items += '<item id="ncx" href="%s"/>' % ('toc.ncx' if manifest_ncx else 'gone.ncx')
        z.writestr('O/c.opf', f'<package><manifest>{items}</manifest><spine>'
                   + ''.join(f'<itemref idref="{n}"/>' for n in docs) + '</spine></package>')
        z.writestr('O/toc.ncx', f'<ncx><navMap>{nav(toc)}</navMap></ncx>')
        for n, body in docs.items():
            z.writestr('O/' + n, f'<html><head><title>x</title></head><body>{body}</body></html>')
    return out.getvalue()


def names(src):
    return [(c['part'], c['title']) for c in src['chapters']]


DOCS = {f'{k}.html': 'x' * 1000 for k in 'abcdefghij'}


def test_parts_from_a_nested_contents_list():
    src = pm.read_epub(epub([('Cover', 'a.html', []),
                             ('Book 1', 'b.html', [('Chapter 1', 'c.html', []), ('Chapter 2', 'd.html', [])]),
                             ('Book 2', 'e.html', [('Chapter 1', 'f.html', []), ('Chapter 2', 'g.html', [])]),
                             ('Epilogue', 'h.html', []),
                             ('Read an Excerpt of Other', 'i.html', [('Chapter 1', 'j.html', [])])], DOCS))
    assert names(src) == [('', 'Book 1'), ('Book 1', 'Chapter 1'), ('Book 1', 'Chapter 2'), ('', 'Book 2'),
                          ('Book 2', 'Chapter 1'), ('Book 2', 'Chapter 2'), ('', 'Epilogue')]
    assert src['chapters'][4]['tf'] == 0.5
    assert all(not src['chapters'][i]['head'] for i in pm.pick_chapters(src['chapters']))


@pytest.mark.parametrize('listed', [True, False])
def test_parts_from_a_flat_contents_list(listed):
    src = pm.read_epub(epub([(t, f'{k}.html', []) for t, k in (
        ('Prologue', 'a'), ('Part One', 'b'), ('Chapter 1', 'c'), ('Chapter 2', 'd'),
        ('Part Two', 'e'), ('Chapter 1', 'f'), ('Chapter 2', 'g'))], DOCS, manifest_ncx=listed))
    assert names(src) == [('', 'Prologue'), ('', 'Part One'), ('Part One', 'Chapter 1'), ('Part One', 'Chapter 2'),
                          ('', 'Part Two'), ('Part Two', 'Chapter 1'), ('Part Two', 'Chapter 2')]


def test_headings_stand_in_for_a_missing_contents_list_and_page_numbers_are_read():
    docs = {f'{i}.html': f'<h2>Chapter {i}</h2>' + ''.join(
        f'<a id="page{i * 10 + k}"/><p>{"y" * 100}</p>' for k in range(10)) for i in range(5)}
    src = pm.read_epub(epub([('Cover', '0.html', [])], docs))
    assert [c['title'] for c in src['chapters']] == [f'Chapter {i}' for i in range(5)]
    assert len(src['pages']) == 50 and src['pages'][-1][1] == 49


def chapter(tf, page, of=400):
    return {'src': 'chapter', 'tf': tf, 'page': page, 'of': of}


def learned(tf, page, ts):
    return {'src': 'start', 'tf': tf, 'page': page, 'of': 400, 'ts': ts}


def test_curve_goes_through_the_points_and_back():
    assert pm.build_curve(None, [], 400) is None
    curve = pm.build_curve(None, [chapter(.25, 110), chapter(.75, 290)], 400)
    assert [pm.page_at(curve, t) for t in (0, .25, .5, .75, 1)] == [0, 110, 200, 290, 400]
    assert all(pm.page_at(curve, pm.text_at(curve, p)) == pytest.approx(p) for p in range(401))


def test_printed_page_numbers_shape_the_gap_between_points():
    # The file's edition spends 30 of its 40 pages on the first half of the stretch.
    src = {'pages': [[.2, 20], [.4, 50], [.6, 60], [.8, 80]]}
    curve = pm.build_curve(src, [chapter(.2, 100), chapter(.6, 140)], 400)
    assert pm.page_at(curve, .4) == pytest.approx(130)


def test_points_that_disagree_are_left_out():
    pts = [chapter(.5, 200), chapter(.9, 100, of=900),       # another edition
           learned(.6, 190, 1),                              # runs backwards
           learned(.51, 203, 2),                             # next to a chapter page
           learned(.7, 280, 3)]
    assert pm.usable_points(pts, 400) == [(.5, 200), (.7, 280)]


@pytest.fixture()
def lined_up(db, reading, monkeypatch):  # noqa: F811
    """A 500-page paper copy whose ebook has parts; Calibre serves the EPUB."""
    monkeypatch.setattr(ereader_api, 'GREATREADS_DB', engine.url.database)
    book = epub([('Part One', 'a.html', [('Chapter 1', 'b.html', []), ('Chapter 2', 'd.html', [])]),
                 ('Part Two', 'e.html', [('Chapter 1', 'f.html', []), ('Chapter 2', 'h.html', [])])], DOCS)

    class Reply:
        status_code, content = 200, book
        def raise_for_status(self): pass
    monkeypatch.setattr(ereader_api.requests, 'get', lambda *a, **k: Reply())
    return reading


def ebook_left_at(client, tf):
    client.put("/api/progress/77", json={"progress": tf, "textFrac": tf, "format": "epub"})


def test_setup_then_guess_then_ebook_resume(client, db, lined_up):
    url = f"/api/readings/{lined_up.id}"
    assert client.get(url + "/paper-start").json()["setup"] is True
    got = client.get(url + "/paper-map").json()
    assert got["available"] and len(got["picks"]) == 3
    ch = {(c["part"], c["title"]): i for i, c in enumerate(got["chapters"])}
    one, two = ch["Part One", "Chapter 1"], ch["Part Two", "Chapter 1"]       # at 10 % and 50 %

    bad = client.put(url + "/paper-map", json={"chapters": [{"i": one, "page": 300}, {"i": two, "page": 60}]})
    assert bad.status_code == 422 and "Part Two, Chapter 1 comes after Part One, Chapter 1" in bad.json()["detail"]
    ok = client.put(url + "/paper-map", json={"chapters": [{"i": one, "page": 60}, {"i": two, "page": 280}]})
    assert ok.status_code == 200

    ebook_left_at(client, .5)
    start = client.get(url + "/paper-start").json()
    assert (start["ask"], start["page"], start["setup"]) == (True, 280, False)
    save(client, lined_up, 60 / 500 * 100)                                    # stop at page 60
    back = client.get("/api/progress/77?as=ebook").json()
    assert back["textFrac"] == pytest.approx(.1) and back["progress"] == pytest.approx(.1)


def test_ebook_reading_moves_the_paper_page_through_the_map(client, db, lined_up):
    client.get(f"/api/readings/{lined_up.id}/paper-map")
    client.put(f"/api/readings/{lined_up.id}/paper-map", json={"chapters": [{"i": 4, "page": 280}]})
    client.put("/api/progress/77", json={"progress": .48, "textFrac": .5, "format": "epub"})
    db.rollback()
    assert db.execute(text("SELECT current_percent FROM read WHERE id=:i"), {"i": lined_up.id}).scalar() == 56


def test_skip_is_remembered(client, lined_up):
    url = f"/api/readings/{lined_up.id}"
    client.put(url + "/paper-map", json={"skip": True})
    assert client.get(url + "/paper-start").json()["setup"] is False


def test_confirmed_start_pages_teach_the_map(client, db, lined_up):
    def points():
        return [(p["tf"], p["page"]) for p in pm.saved(lined_up.book_id)["points"]]
    ebook_left_at(client, .5)
    sitting(client, lined_up, 260 / 5, 54, f"m{lined_up.id}")
    assert points() == [(.5, 260)]
    sitting(client, lined_up, 54, 56, f"n{lined_up.id}")          # paper to paper: nothing new
    assert len(points()) == 1
    ebook_left_at(client, .7)
    sitting(client, lined_up, 20, 21, f"o{lined_up.id}")          # clearly not the same spot
    assert len(points()) == 1
    ebook_left_at(client, .5)
    assert client.get(f"/api/readings/{lined_up.id}/paper-start").json()["page"] == 260


@pytest.mark.parametrize("end, moves", [(48, False), (50, False), (54, True)])
def test_a_late_sitting_only_moves_other_formats_forward(client, db, lined_up, end, moves):  # #561
    ebook_left_at(client, .5)
    before = client.get("/api/progress/77").json()
    sitting(client, lined_up, end - 2, end, f"late{end}-{lined_up.id}", late=True, add_minutes=10)
    after = client.get("/api/progress/77").json()
    assert after["progress"] == pytest.approx(end / 100) if moves else after == before
    assert not [p for p in pm.saved(lined_up.book_id)["points"] if p["src"] == "start"]
    assert day(db, lined_up) == (2000, 10)
    assert db.execute(text("SELECT words, minutes FROM reading_sessions WHERE id=:i"),
                      {"i": f"late{end}-{lined_up.id}"}).one() == (2000, 10)


def test_a_broken_map_never_loses_the_save(client, db, lined_up, monkeypatch):
    def boom(*a):
        raise OSError("no")
    monkeypatch.setattr(pm, "_book_row", boom)
    sitting(client, lined_up, 50, 52, f"p{lined_up.id}")
    assert client.get("/api/progress/77").json()["progress"] == pytest.approx(.52)
    assert client.get(f"/api/readings/{lined_up.id}/paper-start").json()["ask"] is False
