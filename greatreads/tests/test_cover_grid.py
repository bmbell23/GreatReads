"""Grid-sized cover thumbnails + gzip (#420)."""
import gzip
import io
import os
import time

import pytest
from PIL import Image

from greatreads import main as main_mod
from greatreads.cover_thumbs import GRID_WIDTH, grid_thumb_path


def _write_cover(path, size=(1200, 1800), color=(200, 30, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG", quality=95)


def test_thumb_is_made_small_and_cached(tmp_path):
    covers, thumbs = tmp_path / "covers", tmp_path / "thumbs"
    _write_cover(covers / "7.jpg")

    out = grid_thumb_path(7, covers, thumbs)
    assert out == thumbs / "7.jpg"
    with Image.open(out) as im:
        assert im.size == (GRID_WIDTH, GRID_WIDTH * 3 // 2)
    mtime = out.stat().st_mtime_ns

    # Second call reuses the cached file.
    assert grid_thumb_path(7, covers, thumbs) == out
    assert out.stat().st_mtime_ns == mtime
    assert not [p for p in thumbs.iterdir() if p.name.startswith(".")]  # no temp leftovers


def test_newer_source_cover_regenerates_thumb(tmp_path):
    covers, thumbs = tmp_path / "covers", tmp_path / "thumbs"
    _write_cover(covers / "7.jpg", color=(200, 30, 30))
    out = grid_thumb_path(7, covers, thumbs)
    old = time.time() - 100
    os.utime(out, (old, old))  # thumb older than the source

    _write_cover(covers / "7.jpg", color=(30, 30, 200))
    grid_thumb_path(7, covers, thumbs)
    with Image.open(out) as im:
        r, g, b = im.convert("RGB").getpixel((10, 10))
    assert b > r  # the new blue cover, not the old red one


def test_small_source_is_not_upscaled(tmp_path):
    covers, thumbs = tmp_path / "covers", tmp_path / "thumbs"
    _write_cover(covers / "3.jpg", size=(200, 300))
    with Image.open(grid_thumb_path(3, covers, thumbs)) as im:
        assert im.size == (200, 300)


def test_missing_cover_returns_none(tmp_path):
    assert grid_thumb_path(99, tmp_path / "covers", tmp_path / "thumbs") is None


@pytest.fixture()
def grid_dirs(tmp_path, monkeypatch):
    covers, thumbs = tmp_path / "covers", tmp_path / "thumbs"
    monkeypatch.setattr(main_mod, "_grid_thumb_dirs", lambda: (covers, thumbs))
    return covers, thumbs


def test_grid_endpoint_serves_cached_jpeg(client, grid_dirs):
    covers, _ = grid_dirs
    _write_cover(covers / "5.jpg")
    r = client.get("/api/covers/grid/5?v=123")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert "immutable" in r.headers["cache-control"]
    assert "content-encoding" not in r.headers  # images are never gzipped
    with Image.open(io.BytesIO(r.content)) as im:
        assert im.width == GRID_WIDTH


def test_grid_endpoint_404_without_cover(client, grid_dirs):
    assert client.get("/api/covers/grid/404").status_code == 404


def test_api_json_stays_no_store(client):
    r = client.get("/api/readings/tbr?fields=card")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"


def test_big_json_is_gzipped(client):
    path = "/__test_big_json_420"
    main_mod.app.add_api_route(path, lambda: {"rows": ["the crippled god"] * 500})
    try:
        r = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert r.headers.get("content-encoding") == "gzip"
        assert len(r.json()["rows"]) == 500  # TestClient transparently decodes it
        r = client.get(path, headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in r.headers
    finally:
        main_mod.app.router.routes[:] = [
            rt for rt in main_mod.app.router.routes if getattr(rt, "path", None) != path
        ]


def test_ebook_types_are_not_gzipped():
    mw = next(m for m in main_mod.app.user_middleware if m.cls.__name__ == "GZipMiddleware")
    excluded = mw.kwargs["exclude_content_types"]
    for ctype in ("application/epub+zip", "application/octet-stream", "audio/*", "image/jpeg"):
        assert ctype in excluded
