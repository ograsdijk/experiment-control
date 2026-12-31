"""Let worker threads wake a loop that is blocked in a ZMQ poll."""

from __future__ import annotations

import threading
import uuid
from typing import Any

import zmq


class PollWakeup:
    """In-process socket pair that ends a poll when a worker thread is done.

    The poll loop registers `socket` and calls `drain()` after each poll.
    `ring()` may be called from any thread, and at any time, including after
    `close()`. It is only a signal: the loop must still look up the result
    itself, and should keep a poll timeout in case a ring is lost.
    """

    def __init__(self, ctx: zmq.Context) -> None:
        endpoint = f"inproc://poll-wakeup-{uuid.uuid4().hex}"
        # ZMQ sockets are not thread-safe. The lock lets every worker share
        # one sending socket; `socket` belongs to the loop's thread.
        self._lock = threading.Lock()
        self._closed = False
        self.socket: zmq.Socket = ctx.socket(zmq.PULL)
        self.socket.setsockopt(zmq.LINGER, 0)
        self.socket.bind(endpoint)
        self._sender: zmq.Socket = ctx.socket(zmq.PUSH)
        self._sender.setsockopt(zmq.LINGER, 0)
        self._sender.connect(endpoint)

    def ring(self, _source: Any = None) -> None:
        """Wake the loop. The ignored argument lets this be a future's done callback."""
        with self._lock:
            if self._closed:
                return
            try:
                self._sender.send(b"", zmq.NOBLOCK)
            except zmq.ZMQError:
                # Queue full: the loop has unread wake-ups already.
                pass

    def drain(self) -> None:
        """Drop pending wake-ups, so the next poll blocks again."""
        while True:
            try:
                self.socket.recv(zmq.NOBLOCK)
            except zmq.ZMQError:
                return

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._sender.close(0)
        self.socket.close(0)
