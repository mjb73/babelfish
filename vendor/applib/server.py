"""The HTTP application layer: routing, request parsing and responses.

Seventy-one apps in the corpus each wrote this layer by hand — a
``BaseHTTPRequestHandler`` subclass, a chain of ``if self.path.startswith(...)``
branches, a Content-Length dance to read the body, and a JSON error payload
assembled inline.  ``index`` alone was redefined in 18 apps, ``serve_index`` in 9,
and the ``handle_*``/``api_*`` routes in 4-6 apps each.

This module is that layer, once::

    class App(Handler):
        cors = "*"                       # None disables CORS entirely

        @Handler.route("GET", "/api/item/{item_id}")
        def item(self, item_id):
            return {"ok": True, "item": store.get(item_id)}     # dict -> JSON

    if __name__ == "__main__":
        serve(App, port=7864)

What it handles so a route handler does not:
  * path patterns with ``{name}`` captures, and query-string parsing
  * reading ``Content-Length``-delimited bodies with a size cap (413 past it)
  * JSON bodies, urlencoded forms, and inbound ``multipart/form-data`` uploads
  * JSON/text responses that stay correct for HEAD, plus JSON errors
  * exceptions -> a 500 JSON payload and a traceback in the log, never a dead socket
  * one access-log line per request, timed, via ``logging``
  * SIGINT/SIGTERM -> graceful ``shutdown()``

Deliberate choices, because the corpus got these wrong: the body is read exactly
once and cached (a double read hangs the connection), ``max_body`` is enforced
before reading (a 2 GB upload was an OOM, not a 413), and an unknown method gets
JSON like everything else instead of stdlib's HTML.
"""
from __future__ import annotations

import json
import logging
import re
import signal
import threading
import time
import urllib.parse
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as _EMAIL_POLICY
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

__all__ = ["Handler", "Upload", "HttpError", "BodyTooLarge", "parse_multipart",
           "cors_headers", "make_server", "serve", "DEFAULT_PORT"]

DEFAULT_PORT = 7860
_LOG = logging.getLogger("applib.server")
_UNSET = object()
_BODY_METHODS = ("POST", "PUT", "PATCH")
_DEFAULT_MAX_BODY = 8 << 20


# --------------------------------------------------------------------------- #
# errors and uploads
# --------------------------------------------------------------------------- #
class HttpError(Exception):
    """Raise inside a route handler to answer with a specific status.

    >>> HttpError(404, "no such item", code="not_found").status
    404
    """

    def __init__(self, status: int, message: str, *, code: str | None = None,
                 **fields: Any):
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.code = code
        self.fields = fields

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"ok": False, "error": self.message}
        if self.code:
            body["code"] = self.code
        body.update(self.fields)
        return body


class BodyTooLarge(HttpError):
    """The request body exceeded ``Handler.max_body`` (answered as 413)."""

    def __init__(self, size: int, limit: int):
        super().__init__(413, f"request body is {size} bytes; limit is {limit}",
                         code="body_too_large", size=size, limit=limit)


@dataclass
class Upload:
    """One file part of a multipart/form-data request.

    ``data`` holds the bytes because the corpus's uploads are reference images
    that go straight back out to ComfyUI; use :meth:`save` for anything larger.
    """

    field: str
    filename: str
    content_type: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    def save(self, dest: str | Path) -> Path:
        """Write the part to ``dest`` (parents created) and return the path."""
        target = Path(dest).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.data)
        return target

    def as_dict(self) -> dict[str, Any]:
        return {"field": self.field, "filename": self.filename,
                "content_type": self.content_type, "size": self.size}


# --------------------------------------------------------------------------- #
# multipart/form-data (inbound)
# --------------------------------------------------------------------------- #
def parse_multipart(body: bytes, boundary: str) -> dict[str, Any]:
    """Parse a ``multipart/form-data`` body into ``{field: str | Upload}``.

    Handles the shape a browser actually sends: CRLF delimiters, a preamble,
    optional per-part headers, and a closing ``--boundary--``.  Text fields come
    back as ``str``, file fields as :class:`Upload`.  A repeated field name keeps
    the last value — browsers send one per name for the forms these apps use.

    >>> parse_multipart(b'--x\\r\\nContent-Disposition: form-data; name="a"\\r\\n\\r\\nhi\\r\\n--x--\\r\\n', "x")
    {'a': 'hi'}
    """
    if not body or not boundary:
        return {}
    delimiter = b"--" + boundary.encode("utf-8", "replace")
    fields: dict[str, Any] = {}
    for chunk in body.split(delimiter):
        if not chunk or chunk in (b"--\r\n", b"--", b"\r\n"):
            continue
        if chunk.startswith(b"--"):                    # closing delimiter
            continue
        part = chunk[2:] if chunk.startswith(b"\r\n") else chunk
        if part.endswith(b"\r\n"):
            part = part[:-2]
        head, sep, payload = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        try:
            message = BytesParser(policy=_EMAIL_POLICY).parsebytes(head + b"\r\n\r\n")
        except Exception:                              # noqa: BLE001 - malformed part
            continue
        name = message.get_param("name", header="content-disposition")
        if not isinstance(name, str) or not name:
            continue
        filename = message.get_filename()
        content_type = message.get_content_type()
        # The part body is everything after the blank line.  It is taken as bytes
        # directly: parsing it as a MIME payload would silently yield b"" for a
        # header-only message, which is how a 264-byte upload became a 0-byte one.
        data = payload
        if filename is not None:
            fields[name] = Upload(field=name, filename=str(filename),
                                  content_type=content_type, data=data)
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields


# --------------------------------------------------------------------------- #
# CORS
# --------------------------------------------------------------------------- #
def cors_headers(origin: str = "*", *, methods: Iterable[str] = ("GET", "POST", "PUT",
                                                                "PATCH", "DELETE", "OPTIONS"),
                 headers: str = "Content-Type", max_age: int = 600) -> dict[str, str]:
    """The five headers a browser preflight wants, as a dict ready to send."""
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": ", ".join(methods),
        "Access-Control-Allow-Headers": headers,
        "Access-Control-Max-Age": str(int(max_age)),
        "Vary": "Origin",
    }


# --------------------------------------------------------------------------- #
# the handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    """A routing request handler.  Subclass it; add routes; hand it to :func:`serve`.

    Register with the ``@Handler.route(method, pattern)`` decorator or by putting
    ``{(method, pattern): function}`` in a ``routes`` class attribute.  A route
    returns a dict (sent as JSON), a ``(body, content_type)`` tuple, or ``None``
    after writing the response itself with :meth:`json`/:meth:`text`/``serve_static``.

    ``{name}`` in a pattern becomes a keyword argument; the same name is also
    available from the query string via :meth:`param`.
    """

    routes: dict[tuple[str, str], Callable[..., Any]] = {}
    cors: str | None = None                  # "*" or an origin; None sends no CORS headers
    max_body: int = _DEFAULT_MAX_BODY
    quiet: bool = False                      # no access log lines
    default_headers: dict[str, str] = {}
    server_version = "applib/1.0"
    protocol_version = "HTTP/1.1"

    # -- routing table ------------------------------------------------------ #
    @classmethod
    def route(cls, method: str, pattern: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator: ``@Handler.route("GET", "/api/status/{prompt_id}")``."""
        key = (method.upper(), pattern)

        def register(function: Callable[..., Any]) -> Callable[..., Any]:
            setattr(function, "_applib_route", key)
            return function
        return register

    @classmethod
    def _table(cls) -> list[tuple[str, re.Pattern[str] | None, str, Callable[..., Any]]]:
        """``[(method, compiled_or_None, pattern, function)]`` for this class."""
        cached = cls.__dict__.get("_table_cache")
        if cached is not None:
            return cached
        routes: dict[tuple[str, str], Callable[..., Any]] = {}
        for klass in reversed(cls.__mro__):
            for value in vars(klass).values():
                key = getattr(value, "_applib_route", None)
                if key:
                    routes[key] = value
            routes.update(vars(klass).get("routes") or {})
        compiled: list[tuple[str, re.Pattern[str] | None, str, Callable[..., Any]]] = []
        for (method, pattern), function in routes.items():
            regex = None
            if "{" in pattern:
                pieces = re.split(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", pattern)
                regex = re.compile("^" + "".join(
                    re.escape(piece) if index % 2 == 0 else f"(?P<{piece}>[^/]+)"
                    for index, piece in enumerate(pieces)) + "$")
            compiled.append((method.upper(), regex, pattern, function))
        setattr(cls, "_table_cache", compiled)
        return compiled

    # -- request plumbing --------------------------------------------------- #
    @property
    def query(self) -> dict[str, list[str]]:
        """Query string as ``{name: [values]}`` (``?a=1&a=2`` keeps both)."""
        return urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)

    @property
    def path_only(self) -> str:
        """The request path with the query string stripped."""
        return urllib.parse.urlsplit(self.path).path or "/"

    def param(self, name: str, default: Any = None) -> Any:
        """One value: the path capture first, then the query string."""
        if name in getattr(self, "_params", {}):
            return self._params[name]
        values = self.query.get(name)
        return values[0] if values else default

    def body_bytes(self, *, max_bytes: int | None = None) -> bytes:
        """The raw request body, read once and cached.

        Raises :class:`BodyTooLarge` (413) *before* reading past the cap, so an
        oversized upload cannot exhaust memory.
        """
        cached = getattr(self, "_body", None)
        if cached is not None:
            return cached
        if self.command not in _BODY_METHODS:
            self._body = b""
            return self._body
        limit = self.max_body if max_bytes is None else max_bytes
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
                raise HttpError(411, "chunked bodies are not supported; send "
                                     "Content-Length", code="length_required")
            self._body = b""
            return self._body
        try:
            length = int(raw_length)
        except ValueError:
            raise HttpError(400, f"bad Content-Length: {raw_length!r}",
                            code="bad_content_length") from None
        if length < 0:
            raise HttpError(400, "negative Content-Length", code="bad_content_length")
        if length > limit:
            raise BodyTooLarge(length, limit)
        data = self.rfile.read(length) if length else b""
        if len(data) != length:
            raise HttpError(400, f"truncated body: {len(data)} of {length} bytes",
                            code="truncated_body")
        self._body = data
        return data

    def body_json(self, *, default: Any = _UNSET, max_bytes: int | None = None) -> Any:
        """Parse the body as JSON; ``default`` instead of raising on bad JSON."""
        raw = self.body_bytes(max_bytes=max_bytes)
        if not raw.strip():
            return default if default is not _UNSET else {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if default is not _UNSET:
                return default
            raise HttpError(400, f"invalid JSON body: {exc}", code="bad_json") from exc

    def body_form(self, *, max_bytes: int | None = None) -> dict[str, Any]:
        """Form body: multipart when that is the content type, else urlencoded."""
        ctype = (self.headers.get("Content-Type") or "").lower()
        raw = self.body_bytes(max_bytes=max_bytes)
        if ctype.startswith("multipart/form-data"):
            return parse_multipart(raw, self.boundary())
        if ctype.startswith("application/x-www-form-urlencoded"):
            flat = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            return {key: values[-1] for key, values in flat.items()}
        return {}

    def boundary(self) -> str:
        """The multipart boundary, or ``""`` when the request is not multipart."""
        ctype = self.headers.get("Content-Type") or ""
        if "boundary=" not in ctype:
            return ""
        return ctype.split("boundary=", 1)[1].split(";", 1)[0].strip().strip('"')

    def file_field(self, name: str, *, max_bytes: int | None = None) -> Upload | None:
        """The :class:`Upload` for field ``name``, or None if it was not sent."""
        value = self.body_form(max_bytes=max_bytes).get(name)
        return value if isinstance(value, Upload) else None

    # -- responses ---------------------------------------------------------- #
    def json(self, payload: Any, *, status: int = 200,
             headers: Mapping[str, str] | None = None) -> None:
        """Send ``payload`` as JSON.  The first response wins; later calls are logged."""
        if getattr(self, "_sent", False):
            _LOG.warning("%s %s: response already sent, dropping a second json()",
                         getattr(self, "command", "?"), getattr(self, "path", "?"))
            return
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items() if headers else ():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def text(self, body: str | bytes, *, status: int = 200,
             content_type: str = "text/plain; charset=utf-8",
             headers: Mapping[str, str] | None = None) -> None:
        """Send a text/HTML/JS body with an explicit content type."""
        if getattr(self, "_sent", False):
            _LOG.warning("%s %s: response already sent, dropping a second text()",
                         getattr(self, "command", "?"), getattr(self, "path", "?"))
            return
        blob = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(blob)))
        for key, value in headers.items() if headers else ():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(blob)

    def send_response(self, code: int, message: str | None = None) -> None:
        """Record the status for the access log, then send it."""
        self._status = int(code)
        self._sent = True
        super().send_response(code, message)

    def send_error(self, code: int, message: str | None = None,
                   explain: str | None = None) -> None:
        """Answer errors as JSON, not stdlib's HTML page."""
        self.json({"ok": False, "error": message or explain or f"HTTP {code}",
                   "code": code}, status=code)

    def end_headers(self) -> None:
        """Append the configured CORS headers once, then finish the header block."""
        if self.cors and not getattr(self, "_cors_done", False):
            self._cors_done = True
            for key, value in cors_headers(self.cors).items():
                super().send_header(key, value)
        self._sent = True
        super().end_headers()

    # -- logging ------------------------------------------------------------ #
    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        """Suppressed: one timed access line is written at the end of dispatch."""

    def log_message(self, format: str, *args: Any) -> None:      # noqa: A002 - base signature
        if self.quiet:
            return
        _LOG.info("%s %s", self.address_string(), format % args)

    # -- dispatch ----------------------------------------------------------- #
    def do_GET(self) -> None:         # noqa: N802 - http.server naming
        self._dispatch("GET")

    def do_HEAD(self) -> None:        # noqa: N802
        self._dispatch("GET")         # json/text skip the body for HEAD

    def do_POST(self) -> None:        # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:         # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:       # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:      # noqa: N802
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:     # noqa: N802
        if self.cors:
            self.send_response(204)   # end_headers() adds the CORS block
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._dispatch("OPTIONS")

    def _resolve(self, method: str, path: str) -> tuple[Callable[..., Any] | None,
                                                        dict[str, str]]:
        for route_method, regex, pattern, function in self._table():
            if route_method != method:
                continue
            if regex is None:
                if path == pattern:
                    return function, {}
                continue
            match = regex.match(path)
            if match:
                return function, {k: urllib.parse.unquote(v)
                                  for k, v in match.groupdict().items()}
        return None, {}

    def _dispatch(self, method: str) -> None:
        started = time.monotonic()
        self._sent = False
        self._cors_done = False
        self._status = 0
        self._body = None
        self._params = {}
        try:
            function, params = self._resolve(method, self.path_only)
            self._params = params
            if function is None:
                self.json({"ok": False, "error": f"no route for {method} {self.path_only}",
                           "code": "not_found"}, status=404)
                return
            result = function(self, **params)
            if result is None or self._sent:
                return
            if isinstance(result, tuple) and len(result) == 2:
                self.text(result[0], content_type=str(result[1]))
            elif isinstance(result, (bytes, bytearray)):
                self.text(bytes(result), content_type="application/octet-stream")
            elif isinstance(result, str):
                self.text(result)
            else:
                self.json(result)
        except HttpError as exc:
            self.json(exc.payload(), status=exc.status)
        except (BrokenPipeError, ConnectionResetError):
            _LOG.debug("%s %s: client went away", method, self.path_only)
        except Exception as exc:                       # noqa: BLE001 - the server must survive
            _LOG.exception("%s %s failed", method, self.path_only)
            if self._sent:
                # A partial response is already on the wire; a second one would
                # corrupt the stream, so drop the connection instead.
                self.close_connection = True
                return
            self.json({"ok": False, "error": f"{type(exc).__name__}: {exc}",
                       "code": 500}, status=500)
        finally:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            self.log_message('"%s %s" %s %.0fms', method, self.path,
                             self._status or "-", elapsed_ms)


# --------------------------------------------------------------------------- #
# servers
# --------------------------------------------------------------------------- #
class _ThreadingServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(handler_cls: type[Handler], *, host: str = "127.0.0.1", port: int = 0,
                routes: Mapping[tuple[str, str], Callable[..., Any]] | None = None,
                server_class: type[ThreadingHTTPServer] = _ThreadingServer
                ) -> ThreadingHTTPServer:
    """Bind a server for ``handler_cls``; ``port=0`` picks a free one.

    Returns the server without starting it — call ``serve_forever()`` in a thread
    (tests) or hand it to :func:`serve` (an app).  ``routes`` merges extra routes
    into a subclass, so one handler class can be reused by several apps.
    """
    target = handler_cls
    if routes:
        merged: dict[tuple[str, str], Callable[..., Any]] = {}
        for klass in reversed(handler_cls.__mro__):
            merged.update(vars(klass).get("routes") or {})
        merged.update(routes)
        target = type(handler_cls.__name__, (handler_cls,), {"routes": merged,
                                                             "_table_cache": None})
    server = server_class((host, port), target)
    server.applib_handler = target                     # type: ignore[attr-defined]
    return server


def _ensure_logging(level: str) -> None:
    """Give the access log somewhere to go when the app configured nothing.

    A library must not touch logging at import time, but :func:`serve` owns the
    process, and an access log nobody can see is a lie.  If the root logger
    already has handlers the app has its own opinion — respect it.
    """
    if _LOG.handlers or logging.getLogger().handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    _LOG.addHandler(handler)
    _LOG.setLevel(getattr(logging, level.upper(), logging.INFO))
    _LOG.propagate = False


def serve(handler_cls: type[Handler] | Mapping[tuple[str, str], Callable[..., Any]],
          *, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
          routes: Mapping[tuple[str, str], Callable[..., Any]] | None = None,
          open_browser: bool = False, banner: bool = True,
          block: bool = True, log_level: str = "INFO") -> ThreadingHTTPServer:
    """Serve until interrupted; returns the bound server.

    Prints a localhost URL and, when it differs, the LAN one so it can be opened
    from a phone.  ``open_browser=True`` opens the localhost URL once the socket
    is accepting.  ``block=False`` starts ``serve_forever`` in a daemon thread and
    returns immediately (the caller then owns shutdown).

    A bare route mapping is accepted for a one-file app::

        serve({("GET", "/"): lambda self: self.text("<h1>hi</h1>")}, port=7873)
    """
    _ensure_logging(log_level)
    if isinstance(handler_cls, Mapping):
        handler_cls = type("App", (Handler,), {"routes": dict(handler_cls)})
    server = make_server(handler_cls, host=host, port=port, routes=routes)
    bound_port = server.server_address[1]
    if banner:
        print(f"applib: listening on http://{host}:{bound_port}")
        try:
            from .net import local_ip
            lan = local_ip()
            if lan not in ("127.0.0.1", host):
                print(f"applib: from this network http://{lan}:{bound_port}")
        except Exception:                              # noqa: BLE001 - cosmetic only
            pass
    if open_browser:
        def _open() -> None:
            from .net import wait_for_http
            if wait_for_http(f"http://{host}:{bound_port}/", timeout=10.0,
                             expect_ok=False):
                import webbrowser
                webbrowser.open(f"http://{host}:{bound_port}/")
        threading.Thread(target=_open, daemon=True).start()

    def _stop(_signum, _frame) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _stop)
            except (ValueError, OSError):              # not the main thread
                pass

    if not block:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return server


if __name__ == "__main__":                            # minimal smoke app
    class App(Handler):
        @Handler.route("GET", "/")
        def home(self):
            return {"ok": True, "hint": "applib.server is running"}

    serve(App, port=DEFAULT_PORT)
