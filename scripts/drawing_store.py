"""Local content-addressed drawings. Never use filenames or URLs as freshness evidence."""

from __future__ import annotations

import re
from pathlib import Path

from .fetch_schematics import SUPPORTED_EXTENSIONS, detect_extension
from .pipeline_common import sha256_bytes, sha256_file, write_bytes_if_changed


def find_drawings(roots: list[Path], wanted: set[str]) -> dict[str, Path]:
    found = {}
    for root in roots:
        if not root.is_dir():
            raise ValueError(f"Missing object directory: {root}")
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            hashed = bool(re.fullmatch("[a-f0-9]{64}", path.stem))
            if hashed and (path.stem not in wanted or path.stem in found):
                continue
            if not hashed and path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            digest = sha256_file(path)
            if hashed and digest != path.stem:
                raise ValueError(f"Corrupt drawing object: {path}")
            if digest in wanted:
                found.setdefault(digest, path)
    return found


def inspect_drawing(path: Path, digest: str, *, copy_to: Path | None = None) -> dict:
    data = path.read_bytes()
    if sha256_bytes(data) != digest:
        raise ValueError(f"Object changed during build: {digest}")
    ext = detect_extension(data)
    if copy_to:
        target = copy_to / digest
        if target.exists() and sha256_file(target) != digest:
            raise ValueError(f"Refusing to replace corrupt object: {digest}")
        write_bytes_if_changed(target, data)
    drawing = {"sha256": digest, "format": ext[1:], "bytes": len(data)}
    if ext != ".pdf":
        return {**drawing, "pages": [{"page": 1, "page_sha256": digest}]}

    import pymupdf

    pages = []
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        if not len(doc) or doc.needs_pass:
            raise ValueError(f"No readable PDF pages: {digest}")
        for i, page in enumerate(doc, 1):
            # Text coordinates are in unrotated page coordinates. Store normalized
            # top-left x/y/w/h in the displayed orientation, as for reviewed crops.
            words = []
            width, height = page.rect.width, page.rect.height
            for x0, y0, x1, y1, word, *_ in page.get_text("words", sort=True):
                rect = (pymupdf.Rect(x0, y0, x1, y1) * page.rotation_matrix) & page.rect
                if not rect.is_empty:
                    words.append(
                        [
                            word,
                            *[
                                round(v, 7)
                                for v in (
                                    rect.x0 / width,
                                    rect.y0 / height,
                                    rect.width / width,
                                    rect.height / height,
                                )
                            ],
                        ]
                    )
            pages.append(
                {
                    "page": i,
                    "size_pt": [width, height],
                    "page_sha256": sha256_bytes(page.get_pixmap(dpi=72, alpha=False).tobytes("png")),
                    "words": words,
                }
            )
    return {**drawing, "pages": pages}
