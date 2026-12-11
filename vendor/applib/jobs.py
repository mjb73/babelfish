"""Background jobs: run work off the request thread, stream progress, cancel.

Every generator app in the corpus had the same three moving parts written by
hand — a ``threading.Thread(target=worker)``, a module-level ``STATUS`` dict that
handlers polled, and a module-level ``_cancel_requested`` flag (56 threading
functions across 29 apps; the flag appeared in four apps as ``is_cancelled()``).
Fifty-six copies of a thing that is eight lines of state machine, and every copy
leaked its thread on error.

:class:`JobRunner` owns the state machine; :class:`Job` carries one unit of work::

    runner = JobRunner(max_workers=2)
    job = runner.submit(render, prompt="a cat", name="render")

    # in a request handler
    return job.status()                       # {"state": "running", "pct": 40, ...}
    runner.cancel(job.id)

    # in a render function
    def render(job, prompt):
        job.report(pct=10, message="encoding")
        job.check_cancelled()                 # raises JobCancelled
        ...

Each job has its own :class:`applib.web.EventBus` with retained history, so the
SSE half is one line::

    for frame in runner.sse(job.id):
        yield frame

and a browser that reloads after a fast job finished still receives the frames
and a closed stream instead of waiting forever.

Cancellation is cooperative, like the corpus's flag: the runner sets the event
and the worker must call :meth:`Job.check_cancelled` at a safe point.  A render
that ignores it keeps running — the job then reports ``cancelling`` until it
finishes, which is honest rather than pretending the work stopped.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Generator

from .web import EventBus

__all__ = ["Job", "JobRunner", "JobCancelled", "JobState"]

_LOG = logging.getLogger("applib.jobs")


class JobState:
    """The states a :class:`Job` moves through (plain strings, JSON-safe)."""

    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    DONE = "done"
    ERROR = "error"
    CANCELLED = "cancelled"

    TERMINAL = (DONE, ERROR, CANCELLED)


class JobCancelled(Exception):
    """Raised by :meth:`Job.check_cancelled` inside a worker that was cancelled."""


class Job:
    """One unit of work with a status, a progress bus and a cancel flag.

    ``fn(job, *args, **kwargs)`` runs on a worker thread.  Call
    :meth:`report` for progress and :meth:`check_cancelled` at safe points.
    """

    def __init__(self, fn: Callable[..., Any], args: tuple[Any, ...],
                 kwargs: dict[str, Any], *, name: str | None = None,
                 job_id: str | None = None, keep_history: int = 200,
                 min_interval: float = 0.05):
        self.id = job_id or uuid.uuid4().hex[:12]
        self.name = name or getattr(fn, "__name__", "job")
        self.state = JobState.QUEUED
        self.pct = 0.0
        self.message = ""
        self.result: Any = None
        self.error: str | None = None
        self.created_at = time.time()
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.cancel_event = threading.Event()
        self.bus = EventBus(keep_history=keep_history,
                            stop_events=("complete", "error", "cancelled"))
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self._lock = threading.Lock()
        self._min_interval = min_interval
        self._last_publish = 0.0
        self._finished = threading.Event()
        self._future: Future | None = None

    # -- reads -------------------------------------------------------------- #
    @property
    def cancelled(self) -> bool:
        """True once cancellation was requested (the worker may still be running)."""
        return self.cancel_event.is_set()

    @property
    def terminal(self) -> bool:
        return self.state in JobState.TERMINAL

    def status(self) -> dict[str, Any]:
        """A JSON-safe snapshot for a polling handler or a status route."""
        with self._lock:
            data: dict[str, Any] = {
                "id": self.id,
                "name": self.name,
                "state": self.state,
                "pct": round(self.pct, 1),
                "message": self.message,
                "cancelled": self.cancel_event.is_set(),
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "duration": round((self.finished_at or time.time())
                                  - (self.started_at or self.created_at), 3),
            }
            if self.state == JobState.ERROR:
                data["error"] = self.error
            if self.terminal and self.result is not None:
                data["result"] = self.result
            return data

    # -- writes ------------------------------------------------------------- #
    def report(self, *, pct: float | None = None, message: str | None = None,
               force: bool = False, **fields: Any) -> dict[str, Any]:
        """Update progress and publish a ``progress`` frame (throttled).

        Returns the status snapshot, so a worker can log what it just reported.
        Frames are throttled to ``min_interval`` unless ``force``; the terminal
        frame is always published.  Extra keyword fields ride along on the frame.
        """
        with self._lock:
            if pct is not None:
                self.pct = max(0.0, min(100.0, float(pct)))
            if message is not None:
                self.message = str(message)
            snapshot = {"id": self.id, "name": self.name, "state": self.state,
                        "pct": round(self.pct, 1), "message": self.message, **fields}
            now = time.monotonic()
            quiet = not force and (now - self._last_publish) < self._min_interval
            if not quiet:
                self._last_publish = now
        if not quiet:
            self.bus.publish("progress", snapshot)
        return self.status()

    def cancel(self) -> bool:
        """Ask the worker to stop.  True if this call changed anything.

        A queued job is cancelled outright (its future is dropped); a running one
        moves to ``cancelling`` and stops when the worker next checks — or when it
        returns, at which point its result is discarded.
        """
        with self._lock:
            if self.terminal or self.cancel_event.is_set():
                return False
            self.cancel_event.set()
            if self.state == JobState.QUEUED:
                self.state = JobState.CANCELLED
                self.finished_at = time.time()
        if self.state == JobState.CANCELLED:
            if self._future is not None:
                self._future.cancel()
            self._publish_terminal()
            self._finished.set()          # nothing will run: unblock wait() now
        else:
            with self._lock:
                self.state = JobState.CANCELLING
            self.report(force=True, message="cancelling")
        return True

    def check_cancelled(self) -> None:
        """Raise :class:`JobCancelled` if cancellation was requested.

        Call it between phases of work — before an expensive step, inside a loop.
        Nothing here can interrupt a blocking call already in progress.
        """
        if self.cancel_event.is_set():
            raise JobCancelled(self.id)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the job is terminal; True if it finished in time."""
        return self._finished.wait(timeout)

    def raise_for_error(self) -> None:
        """Re-raise the worker's exception, if it failed."""
        if self.state == JobState.ERROR and self.error:
            raise RuntimeError(self.error)

    # -- execution ---------------------------------------------------------- #
    def _run(self) -> None:
        with self._lock:
            if self.state in JobState.TERMINAL:        # cancelled while queued
                self._finished.set()
                return
            if self.cancel_event.is_set():             # cancelled before it started
                self.state = JobState.CANCELLED
                self.finished_at = time.time()
                start = False
            else:
                self.state = JobState.RUNNING
                self.started_at = time.time()
                start = True
        if not start:
            self._publish_terminal()
            self._finished.set()
            return
        self.bus.publish("progress", self.status())
        try:
            value = self._fn(self, *self._args, **self._kwargs)
        except JobCancelled:
            with self._lock:
                self.state = JobState.CANCELLED
                self.finished_at = time.time()
            self._publish_terminal()
        except BaseException as exc:                  # noqa: BLE001 - must not kill the pool
            with self._lock:
                self.state = JobState.ERROR
                self.error = f"{type(exc).__name__}: {exc}"
                self.finished_at = time.time()
            _LOG.exception("job %s (%s) failed", self.id, self.name)
            self._publish_terminal()
        else:
            with self._lock:
                cancelled = self.cancel_event.is_set()
                self.state = JobState.CANCELLED if cancelled else JobState.DONE
                if not cancelled:
                    self.result = value
                    self.pct = 100.0          # a finished job is 100%, whatever was reported
                self.finished_at = time.time()
            self._publish_terminal()
        finally:
            self._finished.set()

    def _publish_terminal(self) -> None:
        """Publish the terminal frame; the bus closes every subscriber after it."""
        event = {JobState.DONE: "complete", JobState.ERROR: "error",
                 JobState.CANCELLED: "cancelled"}.get(self.state, "complete")
        payload = self.status()
        payload.pop("result", None)                   # keep frames small; poll for the result
        self.bus.publish(event, payload)

    def __repr__(self) -> str:                        # pragma: no cover - debugging aid
        return f"<Job {self.id} {self.name} {self.state} {self.pct:.0f}%>"


class JobRunner:
    """A bounded worker pool, a job registry with retention, and their buses.

    ``max_workers`` defaults to 4: these jobs are I/O-bound (ComfyUI, Ollama,
    ffmpeg), so more threads than cores is right.  Finished jobs are kept for
    ``keep`` entries so a browser polling a status route that reloaded a second
    late still finds its job; older ones are forgotten, not leaked.
    """

    def __init__(self, *, max_workers: int = 4, keep: int = 50,
                 keep_history: int = 200, name: str = "applib-job"):
        self.max_workers = max(1, int(max_workers))
        self.keep = max(1, int(keep))
        self.keep_history = keep_history
        self._jobs: "OrderedDict[str, Job]" = OrderedDict()
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers,
                                        thread_name_prefix=name)

    # -- submit ------------------------------------------------------------- #
    def submit(self, fn: Callable[..., Any], *args: Any, name: str | None = None,
               job_id: str | None = None, **kwargs: Any) -> Job:
        """Queue ``fn(job, *args, **kwargs)`` and return its :class:`Job` at once."""
        job = Job(fn, args, kwargs, name=name, job_id=job_id,
                  keep_history=self.keep_history)
        with self._lock:
            self._jobs[job.id] = job
            self._prune()
        job._future = self._pool.submit(job._run)
        return job

    # -- read --------------------------------------------------------------- #
    def get(self, job_id: str) -> Job | None:
        """The job, or None if it was never submitted or has been pruned."""
        with self._lock:
            return self._jobs.get(job_id)

    def status(self, job_id: str) -> dict[str, Any] | None:
        """The status snapshot for one job, or None."""
        job = self.get(job_id)
        return job.status() if job else None

    def jobs(self, *, limit: int = 20, state: str | None = None) -> list[dict[str, Any]]:
        """Status snapshots, newest first, optionally filtered by state."""
        with self._lock:
            found = list(self._jobs.values())
        rows = [job.status() for job in reversed(found)
                if state is None or job.state == state]
        return rows[:max(0, limit)]

    def active(self) -> int:
        """How many jobs are queued or running."""
        with self._lock:
            return sum(1 for job in self._jobs.values()
                       if job.state in (JobState.QUEUED, JobState.RUNNING,
                                        JobState.CANCELLING))

    # -- control ------------------------------------------------------------ #
    def cancel(self, job_id: str) -> bool:
        """Request cancellation of one job; False if unknown or already finished."""
        job = self.get(job_id)
        return job.cancel() if job else False

    def sse(self, job_id: str, *, heartbeat: float | None = 15.0
            ) -> Generator[str, None, None] | None:
        """An SSE frame generator for one job, or None if there is no such job.

        Retained frames are replayed, so a late subscriber sees the whole
        progress history; the stream ends by itself after a terminal event.
        """
        job = self.get(job_id)
        return job.bus.stream() if job else None

    def wait(self, job_id: str, timeout: float | None = None) -> Job | None:
        """Block until that job is terminal (or ``timeout``); returns the job."""
        job = self.get(job_id)
        if job is None:
            return None
        job.wait(timeout)
        return job

    def shutdown(self, *, wait: bool = True, cancel_running: bool = False) -> None:
        """Stop the pool.  ``cancel_running`` sets every live job's cancel flag first."""
        if cancel_running:
            with self._lock:
                live = list(self._jobs.values())
            for job in live:
                job.cancel()
        self._pool.shutdown(wait=wait, cancel_futures=not wait)

    # -- internals ---------------------------------------------------------- #
    def _prune(self) -> None:
        """Drop the oldest finished jobs beyond ``keep`` (called under the lock)."""
        while len(self._jobs) > self.keep:
            for job_id, job in list(self._jobs.items()):
                if job.terminal:
                    del self._jobs[job_id]
                    break
            else:
                return                                # everything is still running
