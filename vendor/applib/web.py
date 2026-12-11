"""Server-sent events, stream helpers and small HTTP conveniences.

Seventeen apps hand-rolled their own SSE: a module-global ``{conn_id: Queue}``
dict, a lock, a generator that formats ``data:`` lines and a ``finally`` that
pops the queue.  :class:`EventBus` is that pattern, once, with the disconnect
handling that most copies got subtly wrong.
"""
from __future__ import annotations

import collections
import json
import mimetypes
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, Generator, Iterable

__all__ = ["sse_event", "EventBus", "Subscription", "tail_file", "stream_lines",
           "stream_sse", "no_cache_headers", "json_ok", "json_error", "SSE_HEADERS",
           "shared_dir", "shared_asset", "serve_shared", "serve_static"]


def _one_field(value: Any) -> str:
    """A value safe to put on a single SSE field line."""
    return str(value).replace("\r", "").replace("\n", "")


def sse_event(data: Any, *, event: str | None = None, event_id: str | None = None,
              retry_ms: int | None = None) -> str:
    """Format one SSE frame.

    ``data`` is JSON-encoded unless it is already a string (strings are passed
    through so you can send multi-line text after converting newlines).

    ``event`` and ``event_id`` are single-line fields: a newline in either would end
    the field and start a new one, so a caller passing a user-supplied event name
    could inject ``event:``/``data:`` lines.  They are stripped to one line here.
    """
    if not isinstance(data, str):
        payload = json.dumps(data, ensure_ascii=False, default=str)
    else:
        payload = data
    payload = payload.replace("\r\n", "\n").replace("\r", "\n")
    lines = [f"data: {line}" for line in payload.split("\n")]
    prefix = ""
    if event:
        prefix += f"event: {_one_field(event)}\n"
    if event_id:
        prefix += f"id: {_one_field(event_id)}\n"
    if retry_ms is not None:
        prefix += f"retry: {int(retry_ms)}\n"
    return prefix + "\n".join(lines) + "\n\n"


SSE_HEADERS = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

# If you send SSE_HEADERS from a BaseHTTPRequestHandler, set
# `self.close_connection = True` when the stream ends: the keep-alive header
# otherwise leaves the socket open and the browser waits for frames that will
# never arrive instead of seeing the stream finish.


def stream_sse(handler: Any, frames: Iterable[str], *, on_disconnect: Callable[[], Any] | None = None) -> int:
    """Send SSE headers and pump ``frames`` to a ``BaseHTTPRequestHandler``.

    The last metre every app was writing by hand:

    >>> stream_sse(self, runner.sse(job_id), on_disconnect=job.cancel)   # doctest: +SKIP

    Returns the number of frames written.  A client that goes away calls
    ``on_disconnect`` (so a cancelled browser tab can stop the work) and does not
    raise.  The connection is closed on the way out: ``Connection: keep-alive``
    without that leaves the socket open and the browser waiting for frames that
    will never arrive.
    """
    handler.send_response(200)
    for key, value in SSE_HEADERS.items():
        handler.send_header(key, value)
    handler.end_headers()
    setattr(handler, "_sent", True)          # a route must not send a second response
    written = 0
    try:
        for frame in frames:
            handler.wfile.write(frame.encode("utf-8"))
            handler.wfile.flush()
            written += 1
    except (BrokenPipeError, ConnectionResetError):
        if on_disconnect is not None:
            on_disconnect()
    finally:
        handler.close_connection = True
    return written


def no_cache_headers() -> dict[str, str]:
    """Headers that stop a browser caching a served HTML shell."""
    return {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"}


def json_ok(**fields: Any) -> dict[str, Any]:
    """``{"ok": True, ...}`` payload used by most handlers in the corpus."""
    return {"ok": True, **fields}


def json_error(message: str, *, code: str | None = None, **fields: Any) -> dict[str, Any]:
    """``{"ok": False, "error": ...}`` payload."""
    payload: dict[str, Any] = {"ok": False, "error": message}
    if code:
        payload["code"] = code
    payload.update(fields)
    return payload


class Subscription:
    """A live client connection on an :class:`EventBus`.

    Iterate it to get SSE frames::

        for frame in sub:
            yield frame

    The iteration ends when :meth:`close` is called or when the bus shuts down.
    Partial iteration is safe: the subscription keeps its position, so
    ``next(iter(sub))`` follows by ``list(sub)`` does not lose frames and does
    not tear the connection down.
    """

    def __init__(self, bus: "EventBus", maxsize: int = 256):
        self._bus = bus
        self._queue: queue.Queue = queue.Queue(maxsize=maxsize)
        self._closed = False
        self.dropped = 0

    def put(self, frame: str) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait(frame)
        except queue.Full:
            # Slow client: drop the oldest frame rather than stalling the
            # publisher (a stalled publisher froze whole apps in the corpus).
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(frame)
            except queue.Empty:
                pass
            self.dropped += 1

    def close(self) -> None:
        """End the stream and deregister from the bus (idempotent)."""
        self._closed = True
        self._bus._remove(self)
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    def __iter__(self) -> "Subscription":
        return self

    def __next__(self) -> str:
        item = self._queue.get()
        if item is None:
            self._closed = True
            self._bus._remove(self)
            raise StopIteration
        return item

    def __enter__(self) -> "Subscription":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class EventBus:
    """Thread-safe fan-out of typed events to SSE subscribers.

    >>> bus = EventBus()
    >>> sub = bus.subscribe()
    >>> bus.publish("progress", {"pct": 50})
    1
    >>> next(iter(sub))
    'event: progress\\ndata: {"pct": 50}\\n\\n'
    """

    def __init__(self, *, heartbeat: float | None = 15.0,
                 stop_events: Iterable[str] = ("complete", "error", "done"),
                 keep_history: int = 0):
        self._subs: set[Subscription] = set()
        self._lock = threading.Lock()
        self._closed = False
        self.heartbeat = heartbeat
        self.stop_events = set(stop_events)
        # Late subscribers otherwise miss everything: publishing reaches only
        # whoever is connected at that instant, so a browser that reloads after
        # a fast job finished would hang forever waiting for an event it missed.
        # keep_history=N replays the last N frames to each new subscriber.
        self._history: collections.deque[str] = collections.deque(maxlen=keep_history or 0)
        self.keep_history = keep_history
        self._terminal_seen = False

    def subscribe(self, *, replay: list[str] | None = None) -> Subscription:
        """Create a subscription; ``replay`` frames are queued first."""
        sub = Subscription(self)
        with self._lock:
            self._subs.add(sub)
        for frame in replay or []:
            sub.put(frame)
        return sub

    def _remove(self, sub: Subscription) -> None:
        with self._lock:
            self._subs.discard(sub)

    @property
    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, event: str | None, data: Any, *, event_id: str | None = None) -> int:
        """Send one event to every subscriber.  Returns the number reached."""
        frame = sse_event(data, event=event, event_id=event_id)
        terminal = event in self.stop_events
        with self._lock:
            targets = list(self._subs)
            if self.keep_history:
                self._history.append(frame)
            if terminal:
                self._terminal_seen = True
        for sub in targets:
            sub.put(frame)
            if terminal:
                sub.close()
        return len(targets)

    @property
    def history(self) -> list[str]:
        """Frames retained for late subscribers (empty unless keep_history was set)."""
        with self._lock:
            return list(self._history)

    @property
    def finished(self) -> bool:
        """True once a terminal event has been published."""
        return self._terminal_seen

    def stream(self, *, replay: list[str] | None = None) -> Generator[str, None, None]:
        """Generator suitable for Flask/FastAPI/Starlette streaming responses.

        Emits an SSE comment as a heartbeat so proxies do not time the
        connection out during quiet periods.  With ``keep_history`` set, a new
        subscriber is replayed the retained frames and the stream ends at once
        if the job already reached a terminal event.
        """
        with self._lock:
            # one lock for both: reading them separately let a terminal publish land
            # between the two and hand a late subscriber an empty, already-closed stream
            if replay is None and self.keep_history:
                replay = list(self._history)
            finished = self._terminal_seen
        if finished:
            for frame in replay or []:
                yield frame
            return
        sub = self.subscribe(replay=replay)
        last = time.monotonic()
        try:
            while True:
                try:
                    frame = sub._queue.get(timeout=1.0)
                except queue.Empty:
                    if self.heartbeat and time.monotonic() - last > self.heartbeat:
                        last = time.monotonic()
                        yield ": keep-alive\n\n"
                    continue
                if frame is None:
                    return
                last = time.monotonic()
                yield frame
        finally:
            sub.close()

    def close(self) -> None:
        """Close every subscriber and refuse new publishes."""
        with self._lock:
            self._closed = True
            subs = list(self._subs)
            self._subs.clear()
        for sub in subs:
            sub.close()


def tail_file(path: str | Path, *, interval: float = 0.5, from_start: bool = False,
              max_read: int = 1 << 20) -> Generator[str, None, None]:
    """Yield text appended to ``path`` as it grows, like ``tail -f``.

    Replaces the per-app log-streaming loops.  Yields nothing while the file is
    missing so it is safe to start before the producer writes anything.
    """
    p = Path(path)
    offset = 0
    if not from_start:
        try:
            offset = p.stat().st_size
        except OSError:
            offset = 0
    while True:
        try:
            size = p.stat().st_size
        except OSError:
            time.sleep(interval)
            continue
        if size < offset:                      # truncated/rotated: start over
            offset = 0
        if size > offset:
            try:
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(offset)
                    chunk = fh.read(min(size - offset, max_read))
                    offset = fh.tell()
            except OSError:
                time.sleep(interval)
                continue
            if chunk:
                yield chunk
                continue
        time.sleep(interval)


def stream_lines(chunks: Iterable[str], *, event: str | None = None) -> Generator[str, None, None]:
    """Wrap a text-chunk iterable (e.g. an LLM token stream) as SSE frames."""
    for chunk in chunks:
        if chunk:
            yield sse_event(chunk, event=event)


# --------------------------------------------------------------------------- #
# static files
# --------------------------------------------------------------------------- #
def _byte_range(value: Any, size: int) -> tuple[int, int] | str | None:
    """Parse one ``Range`` header against ``size``.

    Returns ``(start, end)`` for a satisfiable single range, ``"unsatisfiable"``
    when it starts past the end, and ``None`` when the header is absent, malformed,
    or multi-range (RFC 9110 lets a server answer a multi-range request with the
    whole entity, which is what a plain 200 does).
    """
    if not isinstance(value, str) or not value.strip().lower().startswith("bytes="):
        return None
    spec = value.strip()[len("bytes="):].strip()
    if "," in spec:                       # multi-range: serve the whole file
        return None
    first, dash, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    if not dash or (not first and not last):
        return None
    try:
        if not first:                     # bytes=-N  -> the final N bytes
            length = int(last)
            if length <= 0 or size == 0:
                return "unsatisfiable"
            return (max(0, size - length), size - 1)
        start = int(first)
        if start >= size:
            return "unsatisfiable"
        if not last:                      # bytes=N-  -> to the end
            return (start, size - 1)
        end = int(last)
        if end < start:
            return None                   # malformed; ignore the header
        return (start, min(end, size - 1))
    except ValueError:
        return None


def serve_static(handler, path: str, root: str | os.PathLike, *,
                 default_index: str = "index.html", no_cache: bool = True,
                 spa_fallback: bool = False, ranges: bool = True,
                 chunk: int = 1 << 16) -> bool:
    """Serve a file from ``root`` for a ``BaseHTTPRequestHandler`` instance.

    Handles ``/`` → ``default_index``, blocks path traversal, sets the right
    content type, and with ``spa_fallback=True`` serves the index for unknown
    paths so client-side routing works.  Returns True if it answered::

        def do_GET(self):
            if serve_static(self, self.path, APP_DIR, spa_fallback=True):
                return
            self.send_error(404)

    The body is streamed in ``chunk``-sized blocks, never read whole — a 1 GB video
    used to cost 1 GB of RAM per request.  With ``ranges=True`` (the default) a
    single ``Range`` request gets ``206`` + ``Content-Range``, which is what makes
    ``<video>``/``<audio>`` seekable; a range past the end gets ``416``.  Set
    ``no_cache=False`` to also send ``ETag``/``Last-Modified`` and answer a matching
    ``If-None-Match`` with ``304``.

    This replaces the ``FileResponse`` / ``read_text()`` handler in 31 apps.
    """
    base = Path(root).expanduser().resolve()
    rel = path.split("?", 1)[0].split("#", 1)[0]
    if rel in ("/", ""):
        rel = "/" + default_index
    candidate = (base / rel.lstrip("/")).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return False
    if candidate.is_dir():
        candidate = candidate / default_index
    if not candidate.is_file():
        if not spa_fallback:
            return False
        candidate = base / default_index
        if not candidate.is_file():
            return False
    try:
        info = candidate.stat()
        size = info.st_size
    except OSError:
        return False
    ctype = SHARED_EXTRA_TYPES.get(candidate.suffix.lower()) \
        or mimetypes.guess_type(candidate.name)[0] \
        or "application/octet-stream"
    method = str(getattr(handler, "command", "GET") or "GET").upper()
    request_headers = getattr(handler, "headers", None)
    etag = f'"{size:x}-{info.st_mtime_ns:x}"'

    if not no_cache and request_headers is not None:
        sent = str(request_headers.get("If-None-Match") or "")
        if etag in [part.strip() for part in sent.split(",") if part.strip()]:
            handler.send_response(304)
            handler.send_header("ETag", etag)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return True

    start, end, partial = 0, max(size - 1, 0), False
    parsed = (_byte_range(request_headers.get("Range")
                          if request_headers is not None else None, size)
              if ranges else None)
    if parsed == "unsatisfiable":
        handler.send_response(416)
        handler.send_header("Content-Range", f"bytes */{size}")
        handler.send_header("Content-Length", "0")
        if ranges:
            handler.send_header("Accept-Ranges", "bytes")
        handler.end_headers()
        return True
    if isinstance(parsed, tuple):
        start, end = parsed
        partial = True
    length = (end - start + 1) if size else 0

    handler.send_response(206 if partial else 200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(length))
    if ranges:
        handler.send_header("Accept-Ranges", "bytes")
    if partial:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    if not no_cache:
        from email.utils import formatdate
        handler.send_header("ETag", etag)
        handler.send_header("Last-Modified", formatdate(info.st_mtime, usegmt=True))
    else:
        for key, value in no_cache_headers().items():
            handler.send_header(key, value)
    handler.end_headers()
    if method == "HEAD" or not length:
        return True
    remaining = length
    with candidate.open("rb") as handle:
        handle.seek(start)
        while remaining > 0:
            block = handle.read(min(chunk, remaining))
            if not block:
                break
            handler.wfile.write(block)
            remaining -= len(block)
    return True


# --------------------------------------------------------------------------- #
# shared front-end assets (themes + toast + api bootstrap)
# --------------------------------------------------------------------------- #
SHARED_EXTRA_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".json": "application/json",
}


def shared_dir() -> Path:
    """Directory holding the shared front-end bundle (``shared/`` in the corpus).

    Override with ``APPLIB_SHARED`` when an app must pin its own copy.
    """
    override = os.environ.get("APPLIB_SHARED")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / "personal-files" / "python-projects" / "shared"


def shared_asset(relpath: str) -> tuple[bytes, str] | None:
    """Read one file from the shared bundle: ``(bytes, content_type)`` or ``None``.

    Refuses anything resolving outside the bundle, so a crafted
    ``/shared/../../etc/passwd`` cannot escape.  Caching is disabled upstream by
    the caller; these files are small.
    """
    base = shared_dir()
    if not base.is_dir():
        return None
    candidate = (base / relpath.lstrip("/")).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None                      # traversal attempt
    if not candidate.is_file():
        return None
    ctype = SHARED_EXTRA_TYPES.get(candidate.suffix.lower())
    if ctype is None:
        ctype = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
    return candidate.read_bytes(), ctype


def serve_shared(handler, path: str, *, prefix: str = "/shared/") -> bool:
    """Serve ``/shared/<file>`` from a ``BaseHTTPRequestHandler`` instance.

    Returns True if it answered.  Call it early in ``do_GET``::

        def do_GET(self):
            if serve_shared(self, self.path):
                return
            ...

    For FastAPI: ``app.mount("/shared", StaticFiles(directory=shared_dir()))``.
    For Flask: ``@app.get("/shared/<path:p>")`` +
    ``send_from_directory(shared_dir(), p)``.
    """
    if not path.startswith(prefix):
        return False
    asset = shared_asset(path[len(prefix):])
    if asset is None:
        handler.send_response(404)
        handler.send_header("Content-Type", "text/plain; charset=utf-8")
        handler.end_headers()
        handler.wfile.write(b"not found")
        return True
    body, ctype = asset
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body)
    return True
