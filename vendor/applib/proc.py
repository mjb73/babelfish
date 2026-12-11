"""Process and port helpers.

The corpus contained six variants of "is this port busy", four of "kill whatever
is on port 7861" and several hand-rolled ``subprocess.run`` wrappers.  The
originals all swallowed every exception; these return usable results instead.
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Iterable, Sequence

__all__ = ["is_port_free", "find_free_port", "port_owner_pids", "kill_port",
           "run", "wait_port_free", "ManagedProcess"]


def is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    """True if nothing is accepting connections on ``host:port``.

    Note this is a *connect* probe: a port blocked by a firewall reads as free.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.35)
        return sock.connect_ex((host, port)) != 0


def find_free_port(start: int = 7864, attempts: int = 20, host: str = "127.0.0.1") -> int:
    """First free port at or after ``start``, scanning ``attempts`` ports.

    Falls back to ``start`` when the whole range is busy, matching what the
    apps did (better to fail loudly at bind time than to never start).
    """
    for offset in range(attempts):
        candidate = start + offset
        if is_port_free(candidate, host):
            return candidate
    return start


def port_owner_pids(port: int) -> list[int]:
    """PIDs *listening* on TCP ``port``, via ``ss`` then ``lsof``.

    Returns ``[]`` when neither tool can answer — callers use this to decide
    whether to kill, so a missing tool must not look like "no owner".

    Only listening sockets count.  The corpus fallback ``lsof -t -i :PORT`` matched
    *clients* too, so ``kill_port`` could kill a sibling process that merely had a
    request open to that port (the app's own ComfyUI client, for instance).  That
    fallback is gone; ``ss`` is tried first because it reads /proc and needs no
    setuid helper.
    """
    for cmd in (["ss", "-ltnpH", f"sport = :{port}"],
                ["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"]):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        if res.returncode != 0 or not res.stdout.strip():
            continue
        pids: list[int] = []
        # ss names them: users:(("python3",pid=4321,fd=6)); take only pid=<n> tokens.
        # Accepting any digit token here also matched the queue lengths in the ss
        # header ("LISTEN 0 128 ..."), and kill_port would then signal PID 0 and 128.
        for token in res.stdout.replace(",", " ").split():
            if not token.startswith("pid="):
                continue
            number = token[4:]
            if number.isdigit() and int(number) not in pids:
                pids.append(int(number))
        if pids:
            return pids
        for line in res.stdout.splitlines():          # lsof -t prints one PID per line
            line = line.strip()
            if line.isdigit() and int(line) not in pids:
                pids.append(int(line))
        if pids:
            return pids
    return []


def kill_port(port: int, *, sig: int = signal.SIGTERM, wait: float = 3.0,
              force: bool = True, exclude_self: bool = True) -> list[int]:
    """Terminate whatever listens on ``port`` and wait for the port to free up.

    Returns the PIDs signalled.  ``exclude_self`` (default) refuses to kill the
    calling process — a server that "cleans up its own port" on shutdown would
    otherwise SIGTERM itself and die before it can finish tidying up.
    ``force`` sends SIGKILL if the port is still held after ``wait`` seconds —
    the "stale model loader" case that otherwise needs a manual ``pkill``.
    """
    pids = port_owner_pids(port)
    if exclude_self:
        me = os.getpid()
        pids = [p for p in pids if p != me]
    if not pids:
        return []
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
    if wait:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if is_port_free(port):
                return pids
            time.sleep(0.1)
        if force and not is_port_free(port):
            if sig != signal.SIGKILL:
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                wait_port_free(port, timeout=2.0)      # return once it is actually gone
    return pids


def wait_port_free(port: int, timeout: float = 10.0, host: str = "127.0.0.1",
                   interval: float = 0.1) -> bool:
    """Block until ``port`` is free or ``timeout`` expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_port_free(port, host):
            return True
        time.sleep(interval)
    return is_port_free(port, host)


def run(cmd: Sequence[str] | str, *, timeout: float = 30.0, cwd: str | None = None,
        env: dict | None = None, check: bool = False, input_text: str | None = None,
        shell: bool = False) -> tuple[int, str, str]:
    """Run a command, returning ``(returncode, stdout, stderr)`` as text.

    Never raises for a non-zero exit: callers decide.  ``FileNotFoundError``
    yields ``(127, "", "not found")`` so a missing binary is testable rather
    than an unhandled traceback.
    """
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             cwd=cwd, env=env, input=input_text, shell=shell)
    except FileNotFoundError:
        name = cmd if isinstance(cmd, str) else " ".join(map(str, cmd))
        return 127, "", f"not found: {name}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    if check and res.returncode != 0:
        raise subprocess.CalledProcessError(res.returncode, cmd, res.stdout, res.stderr)
    return res.returncode, res.stdout, res.stderr


class ManagedProcess:
    """A long-running child process with a log file and readiness polling.

    For servers you launch and keep (llama-server, a worker, an inference
    daemon), not one-shot commands — use :func:`run` for those.  It is the
    spawn/poll/terminate/restart dance that six apps each hand-rolled in 80-120
    lines, including the two things they all got wrong: no process group (so
    children survived SIGTERM) and no readiness wait (so the first request after
    start failed).

    >>> proc = ManagedProcess(["sleep", "30"], log_path="/tmp/p.log")
    >>> proc.start().is_running()
    True
    >>> proc.stop()
    True
    """

    def __init__(self, cmd: Sequence[str], *, log_path: str | os.PathLike | None = None,
                 cwd: str | None = None, env: dict | None = None,
                 ready_url: str | None = None, ready_timeout: float = 120.0,
                 ready_interval: float = 0.5, name: str | None = None):
        self.cmd = list(cmd) if not isinstance(cmd, str) else [cmd]
        self.log_path = Path(log_path).expanduser() if log_path else None
        self.cwd = cwd
        self.env = env
        self.ready_url = ready_url
        self.ready_timeout = ready_timeout
        self.ready_interval = ready_interval
        self.name = name or Path(self.cmd[0]).name
        self._proc: subprocess.Popen | None = None
        self._log_fh = None
        self._started_at: float | None = None
        self._exit_code: int | None = None     # kept after stop(): why did it die?

    # -- lifecycle --------------------------------------------------------- #
    def start(self) -> "ManagedProcess":
        """Launch the process with stdout+stderr appended to the log file."""
        if self.is_running():
            return self
        stdout = subprocess.DEVNULL
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_fh = self.log_path.open("a", encoding="utf-8", errors="replace")
            self._log_fh.write(f"\n=== {self.name} start {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
            self._log_fh.flush()
            stdout = self._log_fh
        self._proc = subprocess.Popen(
            self.cmd, cwd=self.cwd, env=self.env, stdout=stdout,
            stderr=subprocess.STDOUT if self.log_path else subprocess.DEVNULL,
            start_new_session=True,          # own process group: SIGTERM reaches children
        )
        self._started_at = time.monotonic()
        return self

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc else None

    def is_running(self) -> bool:
        """True if the child exists and has not exited."""
        return self._proc is not None and self._proc.poll() is None

    def uptime(self) -> float:
        """Seconds since :meth:`start`, or 0.0 if never started."""
        return (time.monotonic() - self._started_at) if self._started_at else 0.0

    def exit_code(self) -> int | None:
        """Exit status once the process has ended, else None.

        Survives :meth:`stop`, so a crashed child can still be diagnosed after
        teardown (a server exiting with 1 is usually a missing model, not a bug).
        """
        if self._proc is not None:
            code = self._proc.poll()
            if code is not None:
                self._exit_code = code
        return self._exit_code

    # -- readiness --------------------------------------------------------- #
    def wait_ready(self, *, timeout: float | None = None) -> bool:
        """Wait until ``ready_url`` answers, the process dies, or time runs out.

        Returns False early if the child exits — so a crashed server fails in
        seconds instead of burning the whole timeout.
        """
        if not self.ready_url:
            return self.is_running()
        from .net import url_ok                     # local import: net has no proc dep
        deadline = time.monotonic() + (timeout if timeout is not None else self.ready_timeout)
        while time.monotonic() < deadline:
            if not self.is_running():
                return False
            if url_ok(self.ready_url, timeout=min(2.0, self.ready_interval + 1.0)):
                return True
            time.sleep(self.ready_interval)
        return False

    # -- logs -------------------------------------------------------------- #
    def log_tail(self, lines: int = 50) -> str:
        """Last ``lines`` lines of the log file (empty string if none)."""
        if not self.log_path or not self.log_path.is_file():
            return ""
        try:
            with self.log_path.open("r", encoding="utf-8", errors="replace") as fh:
                return "".join(fh.readlines()[-lines:])
        except OSError:
            return ""

    # -- teardown ---------------------------------------------------------- #
    def stop(self, *, wait: float = 5.0, force: bool = True) -> bool:
        """Terminate the process group.  True if it is gone afterwards.

        Sends the signal to the whole group so helper children die too, waits up
        to ``wait`` seconds, then SIGKILLs the group if it is still alive.
        """
        proc = self._proc
        if proc is None:
            self._close_log()
            return True
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
            try:
                proc.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                if force:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
        else:
            proc.wait()
        code = proc.poll()
        if code is not None:
            self._exit_code = code
        gone = code is not None
        if gone:
            self._proc = None
            self._close_log()
        return gone

    def restart(self, **kwargs) -> "ManagedProcess":
        """Stop (if running) then start again; kwargs pass to :meth:`start`."""
        self.stop()
        return self.start()

    def _close_log(self) -> None:
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None

    # -- context manager ---------------------------------------------------- #
    def __enter__(self) -> "ManagedProcess":
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.stop()

    def __repr__(self) -> str:                        # pragma: no cover - debugging aid
        state = "running" if self.is_running() else "stopped"
        return f"<ManagedProcess {self.name} pid={self.pid} {state}>"
