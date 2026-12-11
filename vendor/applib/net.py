"""HTTP fetch/download helpers built on urllib only.

Why not requests: half the apps pin requests, half use urllib, and a library
that drags in a dependency for three functions is worse than one that does not.
Anything needing auth headers can pass ``headers`` straight through.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

__all__ = ["fetch_json", "fetch_text", "post_json", "download", "wait_for_http",
           "url_ok", "local_ip", "local_url"]

_UA = "applib/1.0 (+local)"
_UNSET = object()          # "no default given", distinct from default=None


def _request(url: str, *, headers: Mapping[str, str] | None = None,
             timeout: float = 15.0, data: bytes | None = None,
             method: str | None = None) -> urllib.request.Request:
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", _UA)
    req.add_header("Connection", "close")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    return req


def fetch_text(url: str, *, timeout: float = 15.0, retries: int = 2,
               backoff: float = 0.5, headers: Mapping[str, str] | None = None) -> str:
    """GET ``url`` and decode the body as UTF-8.

    Retries transient failures (connection reset, 5xx, 429) with linear
    backoff.  4xx other than 429 raises immediately — retrying a 404 is pointless.
    """
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(_request(url, headers=headers, timeout=timeout),
                                        timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code < 500 and exc.code != 429:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last = exc
        if attempt < retries:
            time.sleep(backoff * (attempt + 1))
    raise RuntimeError(f"fetch_text failed after {retries + 1} attempts: {last}") from last


def fetch_json(url: str, *, timeout: float = 15.0, retries: int = 2,
               headers: Mapping[str, str] | None = None, default: Any = _UNSET) -> Any:
    """GET a JSON document.  Returns ``default`` instead of raising if given.

    ``default=None`` is a usable default: the sentinel separates "not passed" from
    "pass None".  The old ``if default is not None`` test made ``None`` raise, which
    is the one value callers reach for.
    """
    try:
        return json.loads(fetch_text(url, timeout=timeout, retries=retries, headers=headers))
    except Exception:
        if default is not _UNSET:
            return default
        raise


def post_json(url: str, payload: Any, *, timeout: float = 30.0, retries: int = 1,
              backoff: float = 0.5, headers: Mapping[str, str] | None = None) -> Any:
    """POST ``payload`` as JSON and return the decoded response.

    Twenty apps hand-rolled this with ``urlopen(Request(..., data=...))`` — the
    same three lines of header setup, every time.  Retries transient failures
    on the same policy as :func:`fetch_text`: 5xx/429/connection errors retry,
    other 4xx raise immediately because retrying a 400 is pointless.

    Raises ``RuntimeError`` if every attempt fails.
    """
    body = json.dumps(payload).encode("utf-8")
    merged = {"Content-Type": "application/json", **(headers or {})}
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(
                    _request(url, headers=merged, timeout=timeout, data=body,
                             method="POST"), timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return None
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
        except urllib.error.HTTPError as exc:
            last = exc
            exc.close()
            if exc.code < 500 and exc.code != 429:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            last = exc
        if attempt < retries:
            time.sleep(backoff * (attempt + 1))
    raise RuntimeError(f"post_json failed after {retries + 1} attempts: {last}") from last


def local_ip(*, fallback: str = "127.0.0.1") -> str:
    """This machine's LAN address, for printing a URL you can open from a phone.

    Uses a UDP socket to a public address: nothing is sent, but the kernel picks
    the interface it *would* route through, which is the one your phone can
    reach.  Falls back to the hostname lookup, then to ``fallback`` (offline or
    no route), so it never raises.

    >>> local_ip().count(".") == 3
    True
    """
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.2)
            sock.connect(("8.8.8.8", 53))
            address = sock.getsockname()[0]
        if address and not address.startswith("127."):
            return address
    except OSError:
        pass
    try:
        address = socket.gethostbyname(socket.gethostname())
        if address and not address.startswith("127."):
            return address
    except OSError:
        pass
    return fallback


def local_url(port: int, *, scheme: str = "http") -> str:
    """A reachable URL for a local server, for "open this on your phone" prints."""
    return f"{scheme}://{local_ip()}:{port}"


def url_ok(url: str, *, timeout: float = 2.0) -> bool:
    """Cheap liveness probe: True if the URL answers with any HTTP status."""
    try:
        with urllib.request.urlopen(_request(url, timeout=timeout), timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True          # server answered, that is what we asked
    except Exception:
        return False


def wait_for_http(url: str, *, timeout: float = 30.0, interval: float = 0.25,
                  expect_ok: bool = True) -> bool:
    """Poll ``url`` until it answers (or answers 2xx) or ``timeout`` expires.

    Replaces the ``for _ in range(30): sleep(1)`` loops sprinkled through the
    corpus — same semantics, faster first success (0.25s granularity).
    """
    deadline = time.monotonic() + timeout
    while True:
        if url_ok(url, timeout=min(2.0, max(0.25, interval + 1.0))):
            if not expect_ok:
                return True
            try:
                with urllib.request.urlopen(_request(url, timeout=2.0), timeout=2.0):
                    return True
            except urllib.error.HTTPError:
                pass
            except Exception:
                pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _total_from_headers(headers: Mapping[str, str], offset: int) -> int | None:
    """Full entity size from ``Content-Range``, else ``Content-Length`` + offset."""
    content_range = headers.get("Content-Range") or ""
    if "/" in content_range:
        tail = content_range.rsplit("/", 1)[1].strip()
        if tail.isdigit():
            return int(tail)
    length = headers.get("Content-Length")
    if length and str(length).isdigit():
        return int(length) + offset
    return None


def _resumable_offset(part: Path, meta: Path, url: str) -> int:
    """Bytes already on disk for *this* url, or 0 when a resume is unsafe.

    A sidecar records the url and total size: without it a stale ``.part`` from a
    different download would be spliced into this one and silently corrupt the
    result.
    """
    try:
        size = part.stat().st_size
        record = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(record, dict) or record.get("url") != url:
        return 0
    total = record.get("total")
    if not isinstance(total, int) or not 0 < size < total:
        return 0
    return size


def download(url: str, dest: str | os.PathLike, *, timeout: float = 60.0,
             retries: int = 3, backoff: float = 1.0, chunk: int = 1 << 20,
             headers: Mapping[str, str] | None = None,
             progress: Callable[[int, int | None], None] | None = None,
             resume: bool = True) -> Path:
    """Download ``url`` to ``dest`` atomically, verifying the size and resuming.

    Writes to ``dest.part`` and renames on success, so a killed download never
    leaves a truncated file that later looks valid.  ``progress`` is called with
    ``(bytes_written, total_bytes_or_None)`` after each chunk.

    Two things the corpus versions got wrong: a body shorter than its
    ``Content-Length`` was accepted as a complete file (now an error, and the
    attempt is retried), and a retry started from zero (now it asks for
    ``Range: bytes=<have>-`` and appends).  ``dest.part`` plus ``dest.part.json``
    survive a failed run on purpose — that is what makes the next call resume; the
    sidecar pins the url and total size so an unrelated partial file is never
    spliced in.  A server that ignores ``Range`` simply restarts the transfer.
    """
    target = Path(dest).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    meta = target.with_name(target.name + ".part.json")
    last: Exception | None = None
    for attempt in range(retries + 1):
        offset = _resumable_offset(part, meta, url) if resume else 0
        request_headers = dict(headers or {})
        if offset:
            request_headers["Range"] = f"bytes={offset}-"
        try:
            req = _request(url, headers=request_headers, timeout=timeout)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if offset and status != 206:
                    offset = 0                        # server ignored the range
                total = _total_from_headers(resp.headers, offset)
                if total is not None:
                    meta.write_text(json.dumps({"url": url, "total": total}),
                                    encoding="utf-8")
                written = offset
                with part.open("ab" if offset else "wb") as fh:
                    while True:
                        block = resp.read(chunk)
                        if not block:
                            break
                        fh.write(block)
                        written += len(block)
                        if progress:
                            progress(written, total)
                    fh.flush()
                    os.fsync(fh.fileno())
            if total is not None and written != total:
                raise IOError(f"short transfer: {written} of {total} bytes")
            if not written:
                raise IOError("empty response body")
            try:
                meta.unlink()
            except FileNotFoundError:
                pass
            os.replace(part, target)
            return target
        except Exception as exc:                       # noqa: BLE001 - retried below
            last = exc
            if attempt < retries:
                time.sleep(backoff * (2 ** attempt))
    raise RuntimeError(f"download failed after {retries + 1} attempts: {last}") from last
