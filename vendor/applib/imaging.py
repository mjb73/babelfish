"""Image helpers.  Pillow is imported lazily so importing applib never fails
on a machine without it; only the functions that need pixels raise.

The aspect-ratio labeller appeared verbatim in five apps and the thumbnail
pipeline in three, which is why they live here.
"""
from __future__ import annotations

import base64
import io
import mimetypes
import re
from pathlib import Path
from typing import Iterable

__all__ = ["aspect_ratio_label", "parse_aspect_ratio", "image_size", "fit_within",
           "thumbnail", "make_thumbnail_file", "pil_to_data_uri"]

_COMMON_RATIOS = (
    (1 / 1, "1:1"), (16 / 9, "16:9"), (9 / 16, "9:16"),
    (4 / 3, "4:3"), (3 / 4, "3:4"), (21 / 9, "21:9"), (9 / 21, "9:21"),
    (2 / 3, "2:3"), (3 / 2, "3:2"), (5 / 4, "5:4"), (4 / 5, "4:5"),
)


_RATIO_SEP = re.compile(r"\s*[:/xX×]\s*")


def parse_aspect_ratio(value: str | float | int, *,
                       default: tuple[float, float] = (1.0, 1.0)) -> tuple[float, float]:
    """Parse an aspect-ratio string into ``(width, height)`` floats.

    Accepts ``'16:9'``, ``'16/9'``, ``'16x9'``, ``'1.85'`` (a bare ratio, read as
    ``w:1``) and ``'1920x1080'`` (absolute pixels, reduced to a ratio).  Four
    apps in the corpus wrote this by hand for ComfyUI dimension handling.

    >>> parse_aspect_ratio("9:16")
    (9.0, 16.0)
    >>> parse_aspect_ratio("1920x1080")          # doctest: +ELLIPSIS
    (1.777..., 1.0)
    >>> parse_aspect_ratio("junk")
    (1.0, 1.0)
    """
    if isinstance(value, (int, float)):
        return (float(value), 1.0) if value > 0 else default
    text = (value or "").strip().lower().replace(" ", "")
    if not text:
        return default
    if _RATIO_SEP.search(text):
        left, right = _RATIO_SEP.split(text, maxsplit=1)
        try:
            w, h = float(left), float(right)
        except ValueError:
            return default
        if w <= 0 or h <= 0:
            return default
        if w > 100 or h > 100:                  # absolute pixels -> reduce
            divisor = min(w, h)
            return (round(w / divisor, 4), round(h / divisor, 4))
        return (w, h)
    try:
        ratio = float(text)
    except ValueError:
        return default
    return (ratio, 1.0) if ratio > 0 else default


def _pil():
    try:
        from PIL import Image                               # noqa: PLC0415
    except ImportError as exc:                              # pragma: no cover
        raise ImportError("applib.imaging needs Pillow: pip install pillow") from exc
    return Image


def aspect_ratio_label(width: int | float, height: int | float,
                       *, tolerance: float = 0.005) -> str:
    """Human label for a width/height pair, e.g. ``'16:9'``.

    Falls back to a decimal such as ``'1.850'`` when no common ratio matches,
    which is what lets a UI show something sensible for odd crops.

    >>> aspect_ratio_label(1920, 1080)
    '16:9'
    >>> aspect_ratio_label(1, 0)
    '1:1'
    """
    if not height or height <= 0 or not width or width <= 0:
        return "1:1"
    ratio = width / height
    for target, label in _COMMON_RATIOS:
        if abs(ratio - target) < tolerance:
            return label
    return f"{ratio:.3f}"


def image_size(path: str | Path) -> tuple[int, int] | None:
    """(width, height) of an image file, or ``None`` if unreadable.

    Reads only the header, so it is cheap enough for directory listings.
    """
    Image = _pil()
    try:
        with Image.open(path) as img:
            return img.size
    except Exception:
        return None


def fit_within(width: int, height: int, max_width: int, max_height: int,
               *, upscale: bool = False) -> tuple[int, int]:
    """Scale a size down to fit a box, preserving aspect ratio.

    ``upscale=True`` also enlarges small images to fill the box.
    """
    if width <= 0 or height <= 0:
        return max(1, max_width), max(1, max_height)
    scale = min(max_width / width, max_height / height)
    if scale >= 1 and not upscale:
        return width, height
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def thumbnail(source: str | Path, dest: str | Path, size: int = 320,
              *, quality: int = 82, upscale: bool = False) -> Path | None:
    """Write a square-bounded thumbnail of ``source`` to ``dest``.

    Converts to RGB for JPEG targets (RGBA JPEGs are invalid) and preserves
    transparency for PNG/WebP.  Returns ``None`` if the source cannot be read,
    so a caller can skip bad files in a batch instead of aborting.
    """
    Image = _pil()
    src, out = Path(source), Path(dest)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(src) as img:
            img = img.convert("RGBA") if img.mode in ("P", "LA", "RGBA") else img.convert("RGB")
            if not upscale and max(img.size) <= size:
                img.save(out, quality=quality)
                return out
            img.thumbnail((size, size), Image.Resampling.LANCZOS)
            fmt = (out.suffix or ".jpg").lstrip(".").lower()
            if fmt in ("jpg", "jpeg"):
                img.convert("RGB").save(out, "JPEG", quality=quality, optimize=True)
            else:
                img.save(out, quality=quality, optimize=True)
        return out
    except Exception:
        return None


def make_thumbnail_file(source: str | Path, thumb_dir: str | Path, stem: str | None = None,
                        size: int = 320) -> Path | None:
    """Thumbnail ``source`` into ``thumb_dir`` as ``<stem>.jpg``, or None.

    Used by the asset-manager apps for persona/outfit preview grids.  A missing or
    unreadable source returns None like :func:`thumbnail` does — it used to raise
    ``FileNotFoundError`` from the mtime comparison, which aborted a whole grid
    because one file had been deleted.
    """
    key = stem or Path(source).stem
    dest = Path(thumb_dir) / f"{key}.jpg"
    try:
        source_mtime = Path(source).stat().st_mtime
    except OSError:
        return None
    try:
        if dest.is_file() and dest.stat().st_mtime >= source_mtime:
            return dest
    except OSError:
        pass
    return thumbnail(source, dest, size)


def pil_to_data_uri(img, *, fmt: str = "PNG", quality: int = 90) -> str:
    """Encode a PIL image as a ``data:`` URI for inline HTML/JSON delivery."""
    buffer = io.BytesIO()
    save_fmt = fmt.upper()
    if save_fmt in ("JPG", "JPEG"):
        img = img.convert("RGB")
        img.save(buffer, save_fmt, quality=quality)
        mime = "image/jpeg"
    else:
        img.save(buffer, save_fmt)
        mime = mimetypes.types_map.get(f".{save_fmt.lower()}", f"image/{save_fmt.lower()}")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:{mime};base64,{encoded}"
