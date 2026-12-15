"""In-memory performance telemetry for the health panel: recent LLM call timings and system memory.

Nothing here is persisted or contains meeting content: only durations, success flags and timestamps.
"""
from __future__ import annotations

import asyncio
import collections
import os
import re
import subprocess
import sys
import threading
import time

KINDS = ("coach", "task")    # coach = live coaching cards; task = summaries, briefs, rehearsal, rephrase…
_calls: dict[str, collections.deque] = {k: collections.deque(maxlen=40) for k in KINDS}
_lock = threading.Lock()


def record_llm(kind: str, seconds: float, ok: bool) -> None:
    with _lock:
        _calls.setdefault(kind, collections.deque(maxlen=40)).append((time.time(), round(seconds, 2), ok))


def reset() -> None:
    with _lock:
        for d in _calls.values():
            d.clear()


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


def llm_summary(kind: str) -> dict:
    with _lock:
        calls = list(_calls.get(kind, ()))
    ok = [s for _, s, good in calls if good]
    return {"calls": len(calls), "failures": sum(1 for *_, good in calls if not good),
            "p50_s": _pct(ok, 0.5), "p90_s": _pct(ok, 0.9), "last_s": calls[-1][1] if calls else None,
            "last_at": calls[-1][0] if calls else None}


class Timer:
    """`async with perf.Timer("task") as t: ...; t.ok = bool(result)` records one call.
    Cancelled calls (preempted cards) aren't recorded; exceptions count as failures."""

    def __init__(self, kind: str):
        self.kind, self.ok = kind, True

    async def __aenter__(self):
        self.t0 = time.monotonic()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None and issubclass(exc_type, asyncio.CancelledError):
            return False
        record_llm(self.kind, time.monotonic() - self.t0, self.ok and exc_type is None)
        return False


# ---------------------------------------------------------------- memory
# macOS keeps swap allocated long after pressure has passed, and kern.memorystatus_vm_pressure_level
# sits at "warn" (2) for long stretches even when Activity Monitor is green, so neither is a reliable
# low-memory signal on its own. kern.memorystatus_level (% of memory free, what `memory_pressure`
# prints) is; swap only matters while it is growing.
FREE_WARN_PCT = 15
FREE_CRITICAL_PCT = 8
SWAP_WINDOW_S = 600
_mem_cache: tuple[float, dict] | None = None
_swap_samples: collections.deque = collections.deque(maxlen=120)


def _sysctl(name: str) -> str:
    try:
        return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def parse_swapusage(s: str) -> float | None:
    """`total = 2048.00M  used = 1234.50M  free = …` → used GB."""
    m = re.search(r"used\s*=\s*([\d.]+)([KMG])", s or "")
    if not m:
        return None
    mb = float(m[1]) * {"K": 1 / 1024, "M": 1, "G": 1024}[m[2]]
    return round(mb / 1024, 1)


def classify(free_pct: float | None, kernel_level: str | None) -> str | None:
    """normal | warning | critical from free memory; the kernel flag only counts when it says critical."""
    if kernel_level == "4" or (free_pct is not None and free_pct < FREE_CRITICAL_PCT):
        return "critical"
    if free_pct is None:
        return {"1": "normal", "2": "normal"}.get(kernel_level or "")
    return "warning" if free_pct < FREE_WARN_PCT else "normal"


def swap_growth(samples: list[tuple[float, float]], now: float, window_s: float = SWAP_WINDOW_S) -> float | None:
    """How much swap grew within the window (GB); None until there are two samples to compare."""
    recent = [gb for t, gb in samples if now - t <= window_s]
    if len(recent) < 2:
        return None
    return round(max(0.0, recent[-1] - min(recent)), 1)


def app_name(path: str) -> str:
    """`/Applications/Google Chrome.app/…/Google Chrome Helper (Renderer)` → `Google Chrome`."""
    m = re.search(r"/([^/]+)\.app/", path)
    return m[1] if m else os.path.basename(path) or path


def parse_ps(out: str, own_pid: int) -> tuple[list[dict], float | None]:
    """`ps -axo pid=,rss=,comm=` → (top 4 apps by resident memory, this backend's own GB).
    Helper processes are folded into their app; RSS double-counts shared pages, so values are approximate."""
    by_app: dict[str, float] = {}
    own = None
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        gb = int(parts[1]) / 2**20
        if int(parts[0]) == own_pid:
            own = round(gb, 1)
            name = "Eloquent Coach (backend)"
        else:
            name = app_name(parts[2])
        by_app[name] = by_app.get(name, 0.0) + gb
    top = sorted(by_app.items(), key=lambda kv: -kv[1])[:4]
    return [{"name": n, "gb": round(g, 1)} for n, g in top if g >= 0.1], own


def memory() -> dict:
    """{total_gb, free_pct, pressure: normal|warning|critical|None, swap_used_gb, swap_growth_gb,
    top_apps: [{name, gb}], backend_gb}; cached for 10 s."""
    global _mem_cache
    now = time.time()
    if _mem_cache and now - _mem_cache[0] < 10:
        return _mem_cache[1]
    out: dict = {"total_gb": None, "free_pct": None, "pressure": None, "swap_used_gb": None,
                 "swap_growth_gb": None, "top_apps": [], "backend_gb": None}
    try:
        if sys.platform == "darwin":
            total = _sysctl("hw.memsize")
            out["total_gb"] = round(int(total) / 2**30) if total.isdigit() else None
            out["swap_used_gb"] = parse_swapusage(_sysctl("vm.swapusage"))
            level = _sysctl("kern.memorystatus_level")
            out["free_pct"] = int(level) if level.isdigit() else None
            out["pressure"] = classify(out["free_pct"], _sysctl("kern.memorystatus_vm_pressure_level") or None)
        elif os.path.exists("/proc/meminfo"):
            info = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    info[k] = int(v.split()[0]) if v.split() else 0
            out["total_gb"] = round(info.get("MemTotal", 0) / 2**20)
            out["swap_used_gb"] = round((info.get("SwapTotal", 0) - info.get("SwapFree", 0)) / 2**20, 1)
            out["free_pct"] = round(100 * info.get("MemAvailable", 0) / max(1, info.get("MemTotal", 1)))
            out["pressure"] = classify(out["free_pct"], None)
        if out["swap_used_gb"] is not None:
            _swap_samples.append((now, out["swap_used_gb"]))
            out["swap_growth_gb"] = swap_growth(list(_swap_samples), now)
        ps = subprocess.run(["ps", "-axo", "pid=,rss=,comm="], capture_output=True, text=True, timeout=3).stdout
        out["top_apps"], out["backend_gb"] = parse_ps(ps, os.getpid())
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    _mem_cache = (now, out)
    return out
