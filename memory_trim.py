"""Hands freed memory back to the operating system every few minutes.

Railway bills the container's resident memory. CPython frees objects into glibc's heap,
and glibc keeps those pages for reuse instead of returning them, most of all in the
per-thread arenas the `asyncio.to_thread` pool creates. One heavy moment -- a page that
parses weeks of statistics, a vote board decoding phone photos -- therefore left the
process at its peak size for days: production memory climbed in steps from ~0.4 GB after
a restart to 2.7 GB, and never came down. `malloc_trim(0)` returns the free pages of
every arena; the Dockerfile's MALLOC_ARENA_MAX=2 keeps the number of arenas small in the
first place.

Where glibc is absent (macOS, Windows, musl) there is nothing to call and `run` returns
at once.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util

TRIM_INTERVAL_SECONDS = 600


def libc_trim():
    """glibc's malloc_trim, or None where this C library has none."""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        trim = libc.malloc_trim
    except (OSError, AttributeError):
        return None
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    return trim


async def run(interval: float = TRIM_INTERVAL_SECONDS, trim=None, log=print) -> None:
    """Calls malloc_trim(0) every `interval` seconds until cancelled. The call walks the
    whole heap, so it runs on a worker thread rather than on the event loop."""
    trim = trim or libc_trim()
    if trim is None:
        return
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(trim, 0)
        except Exception as e:  # noqa: BLE001 -- trimming is an optimisation, never a reason to crash
            log(f"[memory] malloc_trim failed, no longer trimming: {e}")
            return


_task: asyncio.Task | None = None


def start(log=print) -> asyncio.Task:
    """Starts the trimming loop once per process (kept referenced so it is not collected)."""
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(run(log=log), name="memory_trim")
    return _task
