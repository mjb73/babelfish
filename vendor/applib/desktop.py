"""Desktop integration: the clipboard, the file manager, the notification daemon.

Five apps re-implemented ``read_clipboard`` (wl-paste → xclip → xsel) and five more
shelled out to ``xdg-open`` with no failure path — on a headless box, or over SSH,
``subprocess.run(["xdg-open", ...])`` either raises or silently does nothing.

Everything here is best-effort and returns a boolean or None: an app whose "open
folder" button fails should say so, not crash a request handler.  No function raises
for a missing tool, and none of them assume a display is present.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Sequence

__all__ = ["read_clipboard", "write_clipboard", "open_path", "open_url",
           "open_browser_when_ready", "notify", "is_wayland", "sleep_until"]


def is_wayland() -> bool:
    """True when this session is Wayland (so ``wl-*`` tools are the right ones)."""
    return bool(os.environ.get("WAYLAND_DISPLAY")) or \
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"


def _run(cmd: Sequence[str], *, input_text: str | None = None,
         timeout: float = 2.0) -> subprocess.CompletedProcess | None:
    """Run a tool that may not exist; None when it is missing or fails."""
    if shutil.which(cmd[0]) is None:
        return None
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              input=input_text)
    except (OSError, subprocess.TimeoutExpired):
        return None


def read_clipboard(*, timeout: float = 2.0) -> str | None:
    """Text on the system clipboard, or None if no provider works.

    Tries Wayland first, then X11.  This is the function five apps in the corpus
    wrote by hand; an empty clipboard comes back as ``""``, a broken session as None.
    """
    for cmd in (["wl-paste", "--no-newline"],
                ["xclip", "-selection", "clipboard", "-o"],
                ["xsel", "--clipboard", "--output"]):
        result = _run(cmd, timeout=timeout)
        if result is not None and result.returncode == 0:
            return result.stdout
    return None


def write_clipboard(text: str, *, timeout: float = 2.0) -> bool:
    """Put ``text`` on the clipboard.  True if a provider accepted it."""
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard", "-i"],
                ["xsel", "--clipboard", "--input"]):
        result = _run(cmd, input_text=str(text), timeout=timeout)
        if result is not None and result.returncode == 0:
            return True
    return False


def open_path(path: str | os.PathLike, *, timeout: float = 5.0) -> bool:
    """Open a file or folder in the desktop's default app (``xdg-open``)."""
    target = Path(path).expanduser()
    result = _run(["xdg-open", str(target)], timeout=timeout)
    return bool(result is not None and result.returncode == 0)


def open_url(url: str, *, timeout: float = 5.0) -> bool:
    """Open a URL in the default browser."""
    result = _run(["xdg-open", str(url)], timeout=timeout)
    return bool(result is not None and result.returncode == 0)


def open_browser_when_ready(url: str, *, timeout: float = 15.0,
                            interval: float = 0.25) -> threading.Thread:
    """Open ``url`` once it answers, off the calling thread; returns that thread.

    The pattern every app hand-wrote with ``time.sleep(1); webbrowser.open(...)`` —
    except that the sleep was sometimes too short and the browser showed a connection
    error.  This polls first and gives up quietly.
    """
    def _open() -> None:
        from .net import wait_for_http                 # local: keep import cost down
        if wait_for_http(url, timeout=timeout, interval=interval, expect_ok=False):
            open_url(url)

    thread = threading.Thread(target=_open, name="applib-open-browser", daemon=True)
    thread.start()
    return thread


def notify(title: str, body: str = "", *, timeout_ms: int = 5000,
           icon: str | None = None) -> bool:
    """Send a desktop notification (``notify-send``).  False when unavailable."""
    cmd = ["notify-send", "--app-name=applib", f"--expire-time={int(timeout_ms)}"]
    if icon:
        cmd.append(f"--icon={icon}")
    cmd += [str(title), str(body)]
    result = _run(cmd, timeout=3.0)
    return bool(result is not None and result.returncode == 0)


def sleep_until(deadline_monotonic: float) -> float:
    """Sleep until a ``time.monotonic()`` deadline; returns seconds actually slept.

    Kept here because six apps computed ``time.sleep(max(0, deadline - now))`` and
    one of them slept for a negative number, which raises.
    """
    remaining = max(0.0, float(deadline_monotonic) - time.monotonic())
    if remaining:
        time.sleep(remaining)
    return remaining
