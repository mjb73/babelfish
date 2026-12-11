"""Logging setup: one configured logger per app, to a rotating file and stderr.

Eleven functions across five apps hand-rolled a ``TimedRotatingFileHandler``, and the
rest used bare ``print``.  A library that prides itself on not swallowing exceptions
had no way to report one: ``comfy_poll`` raises a ``RuntimeError`` with the reason, and
the app drops it into a bare ``except`` that prints to a terminal nobody is watching.

:func:`configure` is idempotent — calling it twice will not double every line — and
only touches its own logger, so two apps in one interpreter keep separate files.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import threading
from pathlib import Path

__all__ = ["configure", "get_logger", "install_excepthook"]

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_DATEFMT = "%H:%M:%S"
_MARK = "_applib_handler"


def _already_has(handlers, kind: str) -> bool:
    return any(getattr(handler, _MARK, None) == kind for handler in handlers)


def configure(name: str = "app", *, path: str | os.PathLike | None = None,
              level: str = "INFO", rotate_bytes: int = 5 << 20, backups: int = 3,
              console: bool = True, fmt: str = _FORMAT) -> logging.Logger:
    """Configure (once) a logger that writes to ``path`` and/or stderr.

    ``path`` gets a ``RotatingFileHandler`` (``rotate_bytes``, ``backups`` kept);
    ``console`` adds a stderr handler.  Both are marked, so a second call adds
    nothing — the bug in the corpus copies was a handler per request, which multiplied
    every line and eventually leaked descriptors.

    Returns the logger, so ``configure("myapp", path=...).info("started")`` works.
    """
    logger = logging.getLogger(name)
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    logger.propagate = False
    formatter = logging.Formatter(fmt, _DATEFMT)

    if path is not None and not _already_has(logger.handlers, "file"):
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            target, maxBytes=max(1024, int(rotate_bytes)), backupCount=max(1, int(backups)),
            encoding="utf-8")
        handler.setFormatter(formatter)
        setattr(handler, _MARK, "file")
        logger.addHandler(handler)

    if console and not _already_has(logger.handlers, "console"):
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        setattr(stream, _MARK, "console")
        logger.addHandler(stream)
    return logger


def get_logger(name: str = "app") -> logging.Logger:
    """The stdlib logger for ``name`` — no handlers added, nothing configured."""
    return logging.getLogger(name)


def install_excepthook(logger: logging.Logger | None = None) -> None:
    """Log uncaught exceptions from the main thread *and* worker threads.

    ``threading.excepthook`` exists since 3.8 and is the only way to see a job thread
    that dies: without it the traceback goes to stderr and the UI just stops updating.
    """
    target = logger or get_logger("app")

    def _hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        target.error("uncaught exception", exc_info=(exc_type, exc_value, exc_tb))

    def _thread_hook(args):
        name = getattr(args.thread, "name", "thread")
        if issubclass(args.exc_type, KeyboardInterrupt):
            return
        target.error("uncaught exception in %s", name,
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = _hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_hook
