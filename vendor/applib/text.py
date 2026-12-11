"""Text helpers extracted from the app corpus.

No third-party dependencies.  Everything here is pure and cheap, so these are
safe to call in request handlers and hot loops.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

__all__ = [
    "slugify", "safe_filename", "strip_box_drawing", "human_bytes",
    "truncate", "one_line",
]

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")
_NON_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_BOX_RANGES = range(0x2500, 0x2580)          # box drawing
_BLOCK_RANGES = range(0x2580, 0x25A0)        # block elements
_SPINNERS = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷▁▂▃▄▅▆▇█"


def slugify(value: str, *, sep: str = "-", max_len: int = 80,
            fallback: str | None = None) -> str:
    """Convert arbitrary text to a lowercase URL/filename slug.

    Text with no ASCII letters or digits folds to ``""`` — a Japanese or Cyrillic
    title used to produce an empty filename stem that collapsed to ``.json``.  Pass
    ``fallback="item"`` to get ``item-<6 hex>`` instead, stable for the same input
    and still a valid slug.  The default stays ``""`` so existing callers and tests
    keep their contract.

    >>> slugify("A House in the Rift (v0.8!)")
    'a-house-in-the-rift-v0-8'
    >>> slugify("日本語", fallback="item")[:5]
    'item-'
    """
    if not value:
        return ""
    # NFKD then drop combining marks so "café" -> "cafe" rather than "caf-"
    norm = unicodedata.normalize("NFKD", value)
    ascii_only = norm.encode("ascii", "ignore").decode("ascii") or value
    slug = _SLUG_STRIP.sub(sep, ascii_only.lower()).strip(sep)
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip(sep)
    if not slug and fallback:
        digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:6]
        slug = f"{fallback}{sep}{digest}"[:max_len].rstrip(sep)
    return slug


_WINDOWS_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"] +
    [f"COM{n}" for n in range(1, 10)] + [f"LPT{n}" for n in range(1, 10)])
_MAX_BYTES = 255                     # ext4/XFS/APFS limit for one component


def _cap_bytes(name: str, limit: int = _MAX_BYTES) -> str:
    """Trim to ``limit`` UTF-8 bytes without splitting a character."""
    encoded = name.encode("utf-8")
    if len(encoded) <= limit:
        return name
    return encoded[:limit].decode("utf-8", "ignore")


def safe_filename(name: str, *, default: str = "untitled", max_len: int = 120) -> str:
    """Make ``name`` usable as a single path component.

    Strips directory separators and control characters, collapses whitespace, and
    refuses the reserved names ``.``/``..``.  Does not slugify: spaces and case are
    preserved so the result still looks like the user's title.

    Also caps the encoded length at 255 *bytes* (a 120-character CJK title is legal by
    character count and too long for the filesystem) and dodges the Windows reserved
    stems — ``CON``, ``NUL``, ``COM1``… — by appending ``_``, since a name you cannot
    create on a share is worse than a slightly odd one.
    """
    cleaned = _NON_FILENAME.sub("", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if cleaned in ("", ".", ".."):
        return default
    stem, dot, ext = cleaned.rpartition(".")
    if dot and stem and len(ext) <= 8:
        keep = max_len - len(ext) - 1
        result = f"{stem[:keep].rstrip()}.{ext}"
    else:
        result = cleaned[:max_len].rstrip()
    root = result.split(".", 1)[0]
    if root.upper() in _WINDOWS_RESERVED:
        head, sep, tail = result.partition(".")
        result = f"{head}_{sep}{tail}" if sep else f"{result}_"
    return _cap_bytes(result)


def strip_box_drawing(text: str, *, collapse_blank_lines: bool = True) -> str:
    """Remove box-drawing/block characters and spinner glyphs from text.

    TTS engines read UI table borders and CLI spinners out loud ("vertical
    line, horizontal line"), so strip them before synthesis.  Indentation that
    survives is collapsed, and runs of blank lines are squashed.
    """
    out_chars = []
    for ch in text:
        cp = ord(ch)
        if cp in _BOX_RANGES or cp in _BLOCK_RANGES or ch in _SPINNERS:
            out_chars.append(" ")
        elif cp < 32 and ch not in "\n\t":
            continue
        else:
            out_chars.append(ch)
    out = "".join(out_chars)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[ \t]+\n", "\n", out)
    if collapse_blank_lines:
        out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def human_bytes(num: float, *, precision: int = 1) -> str:
    """Format a byte count the way ``ls -h`` does (binary units).

    >>> human_bytes(1536)
    '1.5 KiB'
    """
    value = float(num)
    sign = "-" if value < 0 else ""
    value = abs(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            if unit == "B":
                return f"{sign}{int(value)} B"
            return f"{sign}{value:.{precision}f} {unit}"
        value /= 1024
    return f"{sign}{value:.{precision}f} PiB"      # pragma: no cover


def truncate(text: str, limit: int, *, ellipsis: str = "…") -> str:
    """Shorten ``text`` to at most ``limit`` characters, ending with an ellipsis."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= len(ellipsis):
        return text[:limit]
    return text[: limit - len(ellipsis)].rstrip() + ellipsis


def one_line(text: str, *, limit: int | None = None) -> str:
    """Collapse all whitespace (including newlines) into single spaces."""
    flat = re.sub(r"\s+", " ", (text or "").strip())
    return truncate(flat, limit) if limit else flat
