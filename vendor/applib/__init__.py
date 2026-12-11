"""applib — reusable functions mined from the local app corpus.

Single source of truth for the plumbing that used to be re-vibed in every new
app: ports and processes, atomic JSON persistence, SSE, host/GPU stats, image
thumbnails, ComfyUI/Ollama clients and text scrubbing.

Everything is stdlib-only except :mod:`applib.imaging` (Pillow, imported
lazily) and :mod:`applib.audio` (shells out to the system ffmpeg/ffprobe).  Configuration is always a keyword argument, never a module global, so
two apps in one interpreter cannot stomp on each other.

Typical use::

    from applib.proc import kill_port, find_free_port
    from applib.store import JsonStore
    from applib.system import gpu_stats, ram_stats
    from applib.web import EventBus

Search the full 3,600-function corpus index from the shell::

    applib-find "gpu stats" --core
"""
from __future__ import annotations

__version__ = "1.0.0"

from . import (audio, cache, clock, desktop, fs, html, imaging, jobs, llm, log,     # noqa: E402
              net, proc, server, store, system, text, web)

#: The two CLI modules are imported on first attribute access.  Importing them here
#: would put ``applib.find`` in ``sys.modules`` before ``python -m applib.find`` gets
#: to run it, which makes the interpreter warn about unpredictable behaviour.
_LAZY = {"find", "rebuild"}

__all__ = ["audio", "cache", "clock", "desktop", "find", "fs", "html", "imaging",
           "jobs", "llm", "log", "net", "proc", "rebuild", "server", "store",
           "system", "text", "web", "__version__"]


def __getattr__(name: str):
    """Import a CLI module on demand (PEP 562), so ``-m applib.find`` stays clean."""
    if name in _LAZY:
        import importlib
        return importlib.import_module(f".{name}", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
