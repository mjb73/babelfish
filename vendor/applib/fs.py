"""Filesystem helpers: atomic writes, unique names, cheap directory facts.

Only :mod:`applib.store` wrote files safely; the other 277 ``writes_file`` functions
in the corpus opened a path for writing and hoped.  A page, a log, an exported image
and a downloaded model all deserve the same temp-file + ``os.replace`` treatment a
settings file gets — otherwise a killed process leaves a half-written file that the
next run happily reads.

Nothing here walks outside the path you give it, nothing creates a global cache, and
every function that can fail on a missing file says what it returns instead.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

__all__ = ["ensure_dir", "write_text", "write_bytes", "read_text", "unique_path",
           "list_dir", "newest_in", "du", "disk_free", "is_within"]


def ensure_dir(path: str | os.PathLike) -> Path:
    """Create ``path`` and any parents; return it.  Idempotent."""
    target = Path(path).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    return target


def _atomic_write(path: Path, data: bytes, *, fsync: bool) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return path


def write_text(path: str | os.PathLike, text: str, *, encoding: str = "utf-8",
               fsync: bool = True) -> Path:
    """Write ``text`` atomically (temp file + replace); returns the path.

    The failure this prevents: a page or a state file half-written when the process
    is killed, which a later read cannot tell from a complete one.

    >>> write_text("/tmp/applib-doc.txt", "hi")      # doctest: +SKIP
    PosixPath('/tmp/applib-doc.txt')
    """
    return _atomic_write(Path(path).expanduser(), str(text).encode(encoding), fsync=fsync)


def write_bytes(path: str | os.PathLike, data: bytes, *, fsync: bool = True) -> Path:
    """Write ``data`` atomically; the exported-image / downloaded-model path."""
    return _atomic_write(Path(path).expanduser(), bytes(data), fsync=fsync)


def read_text(path: str | os.PathLike, *, default: str | None = None,
              encoding: str = "utf-8") -> str | None:
    """Read text, returning ``default`` for a missing or undecodable file."""
    try:
        return Path(path).expanduser().read_text(encoding=encoding)
    except (OSError, UnicodeDecodeError):
        return default


def unique_path(directory: str | os.PathLike, filename: str) -> Path:
    """A path in ``directory`` that does not exist yet: ``a.jpg``, ``a-2.jpg``, …

    Keeps the extension so the result still opens by double-click, which is what
    the corpus's ``f"{stem}_{time.time()}"`` names traded away.

    >>> unique_path("/tmp", "notes.txt").name       # doctest: +SKIP
    'notes.txt'
    """
    base = Path(directory).expanduser() / filename
    if not base.exists():
        return base
    stem, suffix = base.stem, base.suffix
    for number in range(2, 1000):
        candidate = base.with_name(f"{stem}-{number}{suffix}")
        if not candidate.exists():
            return candidate
    return base.with_name(f"{stem}-{time.time_ns()}{suffix}")


def list_dir(directory: str | os.PathLike, *, pattern: str = "*",
             dirs: bool = True, files: bool = True) -> list[dict[str, Any]]:
    """Metadata for the entries of ``directory``, sorted by name.

    Each row is ``{name, path, is_dir, size, mtime}``.  Unreadable entries are
    skipped rather than raising, so listing a media folder with one bad mount
    still returns the rest.
    """
    root = Path(directory).expanduser()
    rows: list[dict[str, Any]] = []
    try:
        entries: Iterable[Path] = sorted(root.glob(pattern))
    except OSError:
        return rows
    for entry in entries:
        try:
            info = entry.stat()
        except OSError:
            continue
        is_dir = entry.is_dir()
        if is_dir and not dirs:
            continue
        if not is_dir and not files:
            continue
        rows.append({"name": entry.name, "path": entry, "is_dir": is_dir,
                     "size": 0 if is_dir else info.st_size, "mtime": info.st_mtime})
    return rows


def newest_in(directory: str | os.PathLike, *, pattern: str = "*") -> Path | None:
    """The most recently modified file under ``directory``, or None."""
    best: tuple[float, Path] | None = None
    for row in list_dir(directory, pattern=pattern, dirs=False):
        if best is None or row["mtime"] > best[0]:
            best = (row["mtime"], row["path"])
    return best[1] if best else None


def du(path: str | os.PathLike) -> int:
    """Total size in bytes of a file or directory tree (symlinks not followed)."""
    root = Path(path).expanduser()
    try:
        if root.is_file():
            return root.stat().st_size
    except OSError:
        return 0
    total = 0
    for current, _dirs, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(current, name)).st_size
            except OSError:
                continue
    return total


def disk_free(path: str | os.PathLike = ".") -> dict[str, Any]:
    """``{total, used, free, percent}`` in bytes for the filesystem holding ``path``.

    Returns zeros instead of raising when the path does not exist, so a status
    gauge can render before the mount is ready.
    """
    try:
        usage = shutil.disk_usage(str(Path(path).expanduser()))
    except OSError:
        return {"total": 0, "used": 0, "free": 0, "percent": 0.0}
    percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
    return {"total": usage.total, "used": usage.used, "free": usage.free,
            "percent": percent}


def is_within(base: str | os.PathLike, path: str | os.PathLike) -> bool:
    """True if ``path`` resolves inside ``base`` — the path-traversal check.

    Written once because every static handler re-derived it, and the copies that
    used ``str.startswith`` let ``/www2`` pass for a request rooted at ``/www``.

    >>> is_within("/srv/www", "/srv/www/a.css")
    True
    >>> is_within("/srv/www", "/srv/www2/a.css")
    False
    """
    root = Path(base).expanduser().resolve()
    candidate = Path(path).expanduser().resolve()
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False
