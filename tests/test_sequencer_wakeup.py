"""Worker threads wake the sequencer's poll when their call finishes.

The polls below use a timeout far above the assertion limit, so a missing
wake-up fails the test instead of being hidden by the 5 ms recheck.
"""

from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import zmq

from experiment_control.sequencer.runtime import (
    ParallelBranchPlan,
    ParallelBranchResult,
)
from experiment_control.sequencer.sequencer import (
    SequencerProcess,
    _ParallelWorkerPool,
)
from experiment_control.utils.zmq_wakeup import PollWakeup

_POLL_MS = 5000
_LIMIT_S = 2.0


class _FakeClient:
    def close(self) -> None:
        pass


class PollWakeupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.wakeup = PollWakeup(zmq.Context.instance())
        self.addCleanup(self.wakeup.close)

    def test_ring_from_another_thread_ends_the_poll(self) -> None:
        timer = threading.Timer(0.05, self.wakeup.ring)
        timer.start()
        self.addCleanup(timer.join)
        start = time.monotonic()
        self.assertTrue(self.wakeup.socket.poll(_POLL_MS))
        self.assertLess(time.monotonic() - start, _LIMIT_S)

    def test_ring_before_the_poll_is_not_lost(self) -> None:
        self.wakeup.ring()
        self.assertTrue(self.wakeup.socket.poll(_POLL_MS))

    def test_drain_clears_every_ring(self) -> None:
        for _ in range(5):
            self.wakeup.ring()
        self.assertTrue(self.wakeup.socket.poll(_POLL_MS))
        # inproc delivers each ring at once, so none can arrive after this.
        self.wakeup.drain()
        self.assertFalse(self.wakeup.socket.poll(20))

    def test_concurrent_rings_and_close(self) -> None:
        with ThreadPoolExecutor(max_workers=8) as pool:
            rings = [pool.submit(self.wakeup.ring) for _ in range(3000)]
            self.wakeup.close()
            for ring in rings:
                ring.result(timeout=5.0)
        self.wakeup.ring()
        self.wakeup.close()


class SequencerWakeupTests(unittest.TestCase):
    def setUp(self) -> None:
        process: Any = object.__new__(SequencerProcess)
        process._wakeup = PollWakeup(zmq.Context.instance())
        self.addCleanup(process._wakeup.close)
        process._context_executor = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(process._context_executor.shutdown)
        self.process = process

    def _wait(self, poll: Callable[[], tuple[bool, Any]]) -> tuple[Any, float]:
        """run()'s order: poll, drain, then look at the results."""
        start = time.monotonic()
        while time.monotonic() - start < 2 * _POLL_MS / 1000.0:
            self.process._wakeup.socket.poll(_POLL_MS)
            self.process._wakeup.drain()
            done, value = poll()
            if done:
                return value, time.monotonic() - start
        self.fail("the dispatch never finished")

    def _run_set_context(self, set_context: Callable[..., None]) -> tuple[Any, float]:
        process = self.process
        process._expect_streams = lambda *_a: time.sleep(0.02)
        process._set_stream_context = set_context
        dispatch = process._begin_set_context([("a", "s"), ("b", "s")], 0, {})
        return self._wait(lambda: process._poll_set_context(dispatch, time.monotonic()))

    def test_set_context_acks_wake_the_poll(self) -> None:
        error, elapsed = self._run_set_context(lambda *_a: time.sleep(0.02))
        self.assertIsNone(error)
        self.assertLess(elapsed, _LIMIT_S)

    def test_failed_set_context_wakes_the_poll(self) -> None:
        def refuse(*_a: Any) -> None:
            raise RuntimeError("refused")

        error, elapsed = self._run_set_context(refuse)
        self.assertEqual(error, "refused")
        self.assertLess(elapsed, _LIMIT_S)

    def test_failed_expect_wakes_the_poll(self) -> None:
        def refuse(*_a: Any) -> None:
            raise RuntimeError("not writing")

        process = self.process
        process._expect_streams = refuse
        dispatch = process._begin_set_context([("a", "s")], 0, {})
        error, elapsed = self._wait(
            lambda: process._poll_set_context(dispatch, time.monotonic())
        )
        self.assertEqual(error, "not writing")
        self.assertLess(elapsed, _LIMIT_S)

    def test_parallel_branches_wake_the_poll(self) -> None:
        def execute(plan: ParallelBranchPlan, _client: Any) -> ParallelBranchResult:
            time.sleep(0.02 * (plan.index + 1))
            return ParallelBranchResult(index=plan.index, ok=True, outputs={})

        process = self.process
        process._parallel_workers = _ParallelWorkerPool(
            worker_count=2,
            client_factory=_FakeClient,  # type: ignore[arg-type]
            execute=execute,
        )
        self.addCleanup(process._parallel_workers.close)
        dispatch = process._begin_parallel(
            [
                ParallelBranchPlan(index=i, operations=(), env={}, path=f"b[{i}]")
                for i in range(2)
            ]
        )
        results, elapsed = self._wait(lambda: process._poll_parallel(dispatch))
        self.assertEqual([r.index for r in results], [0, 1])
        self.assertLess(elapsed, _LIMIT_S)


if __name__ == "__main__":
    unittest.main()
