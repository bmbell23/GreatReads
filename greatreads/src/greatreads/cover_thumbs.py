"""Grid-sized cover thumbnails (#420).

The Library and TBR grids used to load the original cover files: median
~250 KB, up to 5 MB, and 182 MB for the TBR page alone. This module makes a
small JPEG once per cover, caches it on disk, and remakes it whenever the
source cover is newer than the cached copy, so cover edits still show.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

GRID_WIDTH = 360      # ~2x retina for the widest grid card (~180 css px)
GRID_QUALITY = 80


def grid_thumb_path(book_id: int, covers_dir: Path, thumbs_dir: Path) -> Optional[Path]:
    """Return the cached grid thumbnail for ``book_id``, making it if needed.

    Returns None when the book has no source cover. A thumb older than its
    source cover is regenerated. Written via a temp file + rename so a
    concurrent request never reads a half-written JPEG.
    """
    from PIL import Image  # imported lazily, as in the 68 px spine thumb

    src = covers_dir / f"{book_id}.jpg"
    try:
        src_mtime = src.stat().st_mtime
    except FileNotFoundError:
        return None

    thumbs_dir.mkdir(parents=True, exist_ok=True)
    dest = thumbs_dir / f"{book_id}.jpg"
    try:
        if dest.stat().st_mtime >= src_mtime:
            return dest
    except FileNotFoundError:
        pass

    tmp = thumbs_dir / f".{book_id}.{os.getpid()}.tmp.jpg"
    with Image.open(src) as img:
        img = img.convert("RGB")
        img.thumbnail((GRID_WIDTH, GRID_WIDTH * 3), Image.LANCZOS)
        img.save(tmp, "JPEG", quality=GRID_QUALITY, optimize=True, progressive=True)
    os.replace(tmp, dest)
    return dest
