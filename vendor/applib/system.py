"""Host and local-service introspection: CPU, RAM, GPU, ComfyUI, Ollama.

Twelve apps in the corpus shelled out to ``nvidia-smi`` and four re-implemented
``/proc/stat`` sampling with a module-level global for the previous sample.
Here that state lives in a :class:`CpuSampler` instance instead of a global, so
two apps in one process (or two threads) cannot corrupt each other's deltas.
"""
from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass, asdict
from typing import Any

from .net import url_ok

__all__ = ["CpuSampler", "cpu_percent", "ram_stats", "gpu_stats", "GpuStat",
           "comfyui_running", "ollama_models", "ollama_running"]

DEFAULT_COMFY = "http://127.0.0.1:8188"
DEFAULT_OLLAMA = "http://127.0.0.1:11434"


@dataclass
class GpuStat:
    """One GPU's utilisation and memory, in the units nvidia-smi reports."""
    index: int
    util_percent: float
    memory_used_mb: float
    memory_total_mb: float
    name: str = ""

    @property
    def memory_percent(self) -> float:
        if self.memory_total_mb <= 0:
            return 0.0
        return round(self.memory_used_mb / self.memory_total_mb * 100, 1)

    def as_dict(self) -> dict:
        data = asdict(self)
        data["memory_percent"] = self.memory_percent
        return data


def gpu_stats(*, timeout: float = 5.0, strict: bool = False) -> list[GpuStat]:
    """Per-GPU utilisation and VRAM via ``nvidia-smi``.

    Returns ``[]`` when nvidia-smi is absent, which is the correct answer on a
    machine without an NVIDIA card.  That empty list is ambiguous when a card *is*
    present but the driver is wedged: ``strict=True`` raises ``RuntimeError`` with
    nvidia-smi's stderr instead, so a monitor can tell "no GPU" from "GPU is sick".

    >>> gpu_stats(strict=True)[0].index >= 0   # doctest: +SKIP
    True
    """
    query = "index,utilization.gpu,memory.used,memory.total,name"
    try:
        res = subprocess.run(
            ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError:
        if strict:
            raise RuntimeError("nvidia-smi is not installed") from None
        return []
    except subprocess.TimeoutExpired:
        if strict:
            raise RuntimeError(f"nvidia-smi did not answer within {timeout}s") from None
        return []
    if res.returncode != 0:
        if strict:
            detail = (res.stderr or res.stdout or "").strip().splitlines()
            raise RuntimeError("nvidia-smi failed: " +
                               (detail[0][:200] if detail else f"exit {res.returncode}"))
        return []
    stats: list[GpuStat] = []
    for line in res.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            stats.append(GpuStat(
                index=int(parts[0]),
                util_percent=float(parts[1]),
                memory_used_mb=float(parts[2]),
                memory_total_mb=float(parts[3]),
                name=parts[4] if len(parts) > 4 else "",
            ))
        except ValueError:
            continue
    return stats


def ram_stats() -> dict[str, Any]:
    """RAM usage in bytes plus a used percentage, from ``/proc/meminfo``."""
    total = available = 0
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) * 1024
                if total and available:
                    break
    except OSError:
        return {"percent": 0.0, "total": 0, "used": 0, "available": 0}
    used = max(total - available, 0)
    percent = round(used / total * 100, 1) if total else 0.0
    return {"percent": percent, "total": total, "used": used, "available": available}


class CpuSampler:
    """Delta-based CPU percentage from ``/proc/stat``.

    The first call returns ``0.0`` because there is no previous sample to
    subtract; call :meth:`sample` once at startup if you want a warm reading.
    """

    def __init__(self) -> None:
        self._prev: tuple[float, float] | None = None
        self._lock = threading.Lock()

    @staticmethod
    def _read() -> tuple[float, float] | None:
        try:
            with open("/proc/stat", encoding="ascii") as fh:
                parts = fh.readline().split()
        except OSError:
            return None
        if not parts or parts[0] != "cpu" or len(parts) < 9:
            return None
        # guest/guest_nice are already counted in user/nice — leave them out
        values = [float(v) for v in parts[1:9]]
        total = sum(values)
        idle = values[3] + values[4]
        return total - idle, total

    def sample(self) -> float:
        """CPU busy percentage since the previous sample (0.0 on first call)."""
        current = self._read()
        if current is None:
            return 0.0
        with self._lock:
            previous, self._prev = self._prev, current
        if previous is None:
            return 0.0
        delta_used = current[0] - previous[0]
        delta_total = current[1] - previous[1]
        if delta_total <= 0:
            return 0.0
        return round(max(0.0, min(100.0, delta_used / delta_total * 100)), 1)


_DEFAULT_SAMPLER = CpuSampler()


def cpu_percent() -> float:
    """CPU percentage using a module-level sampler (convenience for single use)."""
    return _DEFAULT_SAMPLER.sample()


def comfyui_running(host: str = DEFAULT_COMFY, *, timeout: float = 2.0) -> bool:
    """True if a ComfyUI server answers ``/system_stats`` at ``host``."""
    return url_ok(f"{host.rstrip('/')}/system_stats", timeout=timeout)


def ollama_running(host: str = DEFAULT_OLLAMA, *, timeout: float = 2.0) -> bool:
    """True if an Ollama server answers at ``host``."""
    return url_ok(f"{host.rstrip('/')}/api/tags", timeout=timeout)


def ollama_models(host: str = DEFAULT_OLLAMA, *, timeout: float = 8.0) -> list[str]:
    """Model names installed in Ollama, or ``[]`` if it is down.

    Names are returned exactly as Ollama reports them (``name:tag``), sorted.
    """
    import urllib.request
    try:
        with urllib.request.urlopen(f"{host.rstrip('/')}/api/tags", timeout=timeout) as resp:
            payload: dict = json.load(resp)
    except Exception:
        return []
    names = [m.get("name") or m.get("model") or "" for m in payload.get("models", [])]
    return sorted(n for n in names if n)
