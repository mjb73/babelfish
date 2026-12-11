"""JSON/YAML persistence helpers.

All writes are atomic (write to ``<name>.tmp`` then ``os.replace``) because the
corpus showed the naive ``open(path,'w')`` pattern losing data when two request
handlers wrote the same settings file at once, or when the process was killed
mid-write.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import threading
from pathlib import Path
from typing import Any

__all__ = ["load_json", "save_json", "update_json", "load_yaml", "save_yaml", "JsonStore"]

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _quarantine(path: Path) -> Path | None:
    """Move an unparseable file aside as ``<name>.corrupt-<stamp>``.

    Returns where it went, or None if the rename failed (read-only directory).
    Renaming rather than deleting keeps whatever the user had; renaming rather
    than copying means the next read starts clean instead of failing forever.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.corrupt-{stamp}")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt-{stamp}-{suffix}")
        suffix += 1
    try:
        os.replace(path, candidate)
        return candidate
    except OSError:
        return None


def load_json(path: str | os.PathLike, default: Any = None, *,
              quarantine: bool = False) -> Any:
    """Read JSON from ``path``; return ``default`` if missing or malformed.

    Malformed input returns ``default`` rather than raising: every app in the
    corpus wanted "start from defaults" behaviour on a corrupt settings file,
    and silently crashing the server on startup was never what anyone meant.

    ``quarantine=True`` renames the damaged file to ``<name>.corrupt-<stamp>``
    before returning, so the copy that was going to be overwritten by the next
    save survives.  Off by default: this function also reads third-party files
    (workflow JSON, a ComfyUI snapshot) that the caller has no business renaming.
    """
    p = Path(path)
    try:
        with p.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, UnicodeDecodeError):
        if quarantine:
            _quarantine(p)
        return default
    except OSError:
        return default


def _fsync_dir(directory: Path) -> None:
    """Flush the directory entry too, so the rename survives a power cut.

    ``os.replace`` is atomic against a crash of the process, but the *rename* itself
    lives in the directory's metadata until that is flushed.  Best-effort: some
    filesystems and platforms refuse a directory fd, and failing to fsync a directory
    must not fail the save.
    """
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def save_json(path: str | os.PathLike, data: Any, *, indent: int | None = 2,
              ensure_ascii: bool = False) -> Path:
    """Atomically write ``data`` as JSON to ``path`` (parents created).

    Returns the path written.  Uses a same-directory temp file so the replace
    stays atomic on the same filesystem.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=indent, ensure_ascii=ensure_ascii)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
        _fsync_dir(p.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return p


def update_json(path: str | os.PathLike, **changes: Any) -> dict:
    """Merge ``changes`` into the dict stored at ``path`` and save it.

    Read-modify-write is done under a per-path lock so two handlers in the same
    process cannot clobber each other (the corpus bug this replaces).
    """
    p = Path(path)
    with _lock_for(p):
        # quarantine: this is a read-modify-write, so a damaged file would be
        # overwritten by the merge rather than merely ignored
        current = load_json(p, default={}, quarantine=True)
        if not isinstance(current, dict):
            current = {}
        current.update(changes)
        save_json(p, current)
        return current


def load_yaml(path: str | os.PathLike, default: Any = None) -> Any:
    """Read YAML if PyYAML is installed, else raise ImportError with a hint."""
    try:
        import yaml                                     # noqa: PLC0415
    except ImportError as exc:                          # pragma: no cover
        raise ImportError("load_yaml needs PyYAML: pip install pyyaml") from exc
    p = Path(path)
    try:
        with p.open("r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except (FileNotFoundError, OSError):
        return default


def save_yaml(path: str | os.PathLike, data: Any) -> Path:
    """Atomically write ``data`` as YAML."""
    try:
        import yaml                                     # noqa: PLC0415
    except ImportError as exc:                          # pragma: no cover
        raise ImportError("save_yaml needs PyYAML: pip install pyyaml") from exc
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh, sort_keys=False, allow_unicode=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
        _fsync_dir(p.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return p


class JsonStore:
    """A settings document backed by one JSON file.

    Replaces the ``_load_user_settings`` / ``_save_user_settings`` quartet that
    appeared in four apps with module-global paths.

    Two instances on one path no longer clobber each other: every read-modify-write
    takes the same per-path lock as :func:`update_json`, and the in-memory copy is
    revalidated against the file's ``mtime_ns``/size before it is trusted (the
    corpus bug this replaces: ``a.set(x)``, ``a.set(y)``, ``b.set(z)`` silently lost
    ``y``).  The lock is process-local — two *processes* writing one file still need
    an ``flock``.

    >>> import tempfile, pathlib
    >>> path = pathlib.Path(tempfile.mkdtemp()) / "settings.json"
    >>> store = JsonStore(path, default={"theme": "dark"})
    >>> store.get("theme")
    'dark'
    >>> store.set("theme", "light")
    'light'
    """

    def __init__(self, path: str | os.PathLike, default: dict | None = None):
        self.path = Path(path).expanduser()
        self._default = dict(default or {})
        self._cache: dict | None = None
        self._stamp: tuple[int, int] | None = None
        self._lock = _lock_for(self.path)
        self.corrupt_path: Path | None = None      # set when a damaged file was moved aside

    # -- internals (call with the lock held) -------------------------------- #
    def _disk_stamp(self) -> tuple[int, int] | None:
        try:
            info = self.path.stat()
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def _read(self) -> dict:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return dict(self._default)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.corrupt_path = _quarantine(self.path)
            return dict(self._default)
        except OSError:
            return dict(self._default)
        if not isinstance(data, dict):
            return dict(self._default)
        merged = dict(self._default)
        merged.update(data)
        return merged

    def _load_locked(self) -> dict:
        stamp = self._disk_stamp()
        if self._cache is None or stamp != self._stamp:
            self._cache = self._read()
            self._stamp = self._disk_stamp()       # re-stat: a damaged file was moved aside
        return self._cache

    def _write_locked(self) -> Path:
        if self._cache is None:
            self._cache = self._read()
        written = save_json(self.path, self._cache)
        self._stamp = self._disk_stamp()
        return written

    # -- public ------------------------------------------------------------- #
    def load(self) -> dict:
        """Current document, re-read from disk when the file changed underneath."""
        with self._lock:
            return self._load_locked()

    def save(self) -> Path:
        """Persist the in-memory document."""
        with self._lock:
            return self._write_locked()

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._load_locked().get(key, default)

    def set(self, key: str, value: Any) -> Any:
        """Set one key, persist, return the stored value."""
        with self._lock:
            self._load_locked()[key] = value
            self._write_locked()
            return value

    def update(self, **changes: Any) -> dict:
        with self._lock:
            document = self._load_locked()
            document.update(changes)
            self._write_locked()
            return dict(document)

    def refresh(self) -> dict:
        """Drop the cache so the next access re-reads the file."""
        with self._lock:
            self._cache = None
            self._stamp = None
            return self._load_locked()
