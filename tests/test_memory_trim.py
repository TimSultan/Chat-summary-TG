"""memory_trim: freed memory goes back to the OS, off the event loop, without ever crashing."""

import asyncio
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import memory_trim
from tests.async_case import AsyncTestCase

ROOT = Path(__file__).resolve().parents[1]


class MemoryTrimTests(AsyncTestCase):
    async def test_trims_on_a_worker_thread_every_interval(self):
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        calls = []
        three = asyncio.Event()

        def trim(pad):
            calls.append((pad, threading.get_ident()))
            if len(calls) == 3:
                loop.call_soon_threadsafe(three.set)
            return 1

        task = asyncio.create_task(memory_trim.run(interval=0, trim=trim))
        await asyncio.wait_for(three.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual([pad for pad, _ in calls[:3]], [0, 0, 0])
        self.assertTrue(all(thread != loop_thread for _, thread in calls))

    async def test_no_malloc_trim_means_nothing_runs(self):
        with patch.object(memory_trim, "libc_trim", return_value=None):
            await asyncio.wait_for(memory_trim.run(interval=0), 1)

    async def test_a_failing_trim_is_logged_once_and_stops(self):
        logged = []

        def broken(pad):
            raise OSError("no heap")

        await asyncio.wait_for(memory_trim.run(interval=0, trim=broken, log=logged.append), 5)
        self.assertEqual(len(logged), 1)
        self.assertIn("malloc_trim failed", logged[0])

    async def test_start_runs_one_loop_per_process(self):
        memory_trim._task = None
        try:
            with patch.object(memory_trim, "TRIM_INTERVAL_SECONDS", 3600):
                first = memory_trim.start()
                self.assertIs(memory_trim.start(), first)
        finally:
            first.cancel()
            memory_trim._task = None


class MemoryTrimWiringTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "glibc only")
    def test_glibc_trim_is_found_and_callable(self):
        trim = memory_trim.libc_trim()
        self.assertIsNotNone(trim)
        self.assertIn(trim(0), (0, 1))

    def test_the_bot_starts_trimming_and_the_image_limits_arenas(self):
        listener = (ROOT / "listener.py").read_text(encoding="utf-8")
        main = listener[listener.index("async def main():"):]
        self.assertIn("memory_trim.start()", main[:600])
        self.assertIn("MALLOC_ARENA_MAX=2", (ROOT / "Dockerfile").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
