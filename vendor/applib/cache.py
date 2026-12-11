"""Caching and retry decorators for the functions that call out and cost something.

Ninety-two functions across twenty apps cached something with a module-level dict and
never expired it (or expired it with an unguarded ``if now - stamp > 60``), and nine
retried with a ``for _ in range(3): try: ... except: pass`` that swallowed the reason.
Both patterns are decorators here, with the bookkeeping testable.

Neither decorator changes the function's signature or wraps exceptions it was not
asked to wrap.  ``ttl_cache`` is thread-safe for reads and writes but does not
single-flight: two threads that miss at the same instant both compute.  That is
deliberate — holding a lock across a slow HTTP call serialised whole apps in the
corpus — and it is called out here so nobody is surprised.
"""
from __future__ import annotations

import functools
import random
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Iterable, TypeVar

__all__ = ["ttl_cache", "memoize", "retry"]

F = TypeVar("F", bound=Callable[..., Any])


def ttl_cache(seconds: float | None = 60.0, *, maxsize: int = 128) -> Callable[[F], F]:
    """Cache results for ``seconds`` (``None`` = forever), up to ``maxsize`` entries.

    Keys are the arguments, so unhashable arguments (a list, a dict) bypass the cache
    instead of raising.  The wrapped function gets ``cache_clear()`` and
    ``cache_info()`` (``{hits, misses, size, maxsize, ttl}``).

    >>> calls = []
    >>> @ttl_cache(3600)
    ... def double(n):
    ...     calls.append(n)
    ...     return n * 2
    >>> double(2), double(2), len(calls)
    (4, 4, 1)
    """
    def decorate(function: F) -> F:
        store: "OrderedDict[Any, tuple[float, Any]]" = OrderedDict()
        lock = threading.Lock()
        stats = {"hits": 0, "misses": 0}

        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                key: Any = (args, tuple(sorted(kwargs.items())))
                hash(key)
            except TypeError:                      # unhashable argument: not cacheable
                return function(*args, **kwargs)
            now = time.monotonic()
            with lock:
                entry = store.get(key)
                if entry is not None and entry[0] > now:
                    store.move_to_end(key)
                    stats["hits"] += 1
                    return entry[1]
            value = function(*args, **kwargs)
            with lock:
                expires = float("inf") if seconds is None else time.monotonic() + float(seconds)
                store[key] = (expires, value)
                store.move_to_end(key)
                while len(store) > max(1, int(maxsize)):
                    store.popitem(last=False)
                stats["misses"] += 1
            return value

        def cache_clear() -> None:
            with lock:
                store.clear()

        def cache_info() -> dict[str, Any]:
            with lock:
                return {"hits": stats["hits"], "misses": stats["misses"],
                        "size": len(store), "maxsize": maxsize, "ttl": seconds}

        wrapper.cache_clear = cache_clear             # type: ignore[attr-defined]
        wrapper.cache_info = cache_info               # type: ignore[attr-defined]
        return wrapper                                # type: ignore[return-value]
    return decorate


def memoize(maxsize: int = 128) -> Callable[[F], F]:
    """``ttl_cache`` that never expires — for pure functions with hashable arguments."""
    return ttl_cache(None, maxsize=maxsize)


def retry(attempts: int = 3, *, delay: float = 0.5, backoff: float = 2.0,
          exceptions: Iterable[type[BaseException]] = (Exception,),
          on_error: Callable[[BaseException, int], None] | None = None,
          jitter: float = 0.0) -> Callable[[F], F]:
    """Retry a function up to ``attempts`` times with exponential backoff.

    Only ``exceptions`` are retried; anything else propagates immediately.  The final
    failure is re-raised with its original traceback — the corpus pattern of
    ``except Exception: pass`` returned ``None`` and made a broken service look like an
    empty result.  ``on_error(exc, attempt)`` is called before each retry, so a caller
    can log or publish progress without wrapping the body.

    Delays are ``delay * backoff**(attempt-1)`` plus up to ``jitter`` seconds.

    >>> calls = []
    >>> @retry(3, delay=0)
    ... def flaky():
    ...     calls.append(1)
    ...     if len(calls) < 3:
    ...         raise ConnectionError("again")
    ...     return "ok"
    >>> flaky()
    'ok'
    """
    wanted = tuple(exceptions)
    tries = max(1, int(attempts))

    def decorate(function: F) -> F:
        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            last: BaseException | None = None
            for attempt in range(1, tries + 1):
                try:
                    return function(*args, **kwargs)
                except wanted as exc:              # noqa: PERF203 - the retry is the point
                    last = exc
                    if attempt >= tries:
                        break
                    if on_error is not None:
                        on_error(exc, attempt)
                    pause = float(delay) * (float(backoff) ** (attempt - 1))
                    if jitter:
                        pause += random.uniform(0, float(jitter))
                    if pause > 0:
                        time.sleep(pause)
            assert last is not None
            raise last
        return wrapper                                # type: ignore[return-value]
    return decorate
