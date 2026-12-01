"""Bound MCP workers without borrowing the UI's default AnyIO worker capacity."""

import asyncio
import threading

import anyio
from app.infra.work_queue import WorkQueue, request_cancelled


class ToolRequestCancelled(Exception):
    """The HTTP caller disconnected before this callable started."""


request_disconnected = request_cancelled


class ToolLane:
    def __init__(self, capacity):
        self._queue = WorkQueue(capacity)
        self.limiter = anyio.CapacityLimiter(capacity)
        self._ownership_lock = threading.Lock()
        self._owned = 0

    @property
    def quiescent(self):
        with self._ownership_lock:
            return self._owned == 0

    @property
    def active_count(self):
        # A small observational counter; health must not wait for worker locks.
        return self._owned

    def _release(self):
        with self._ownership_lock:
            self._owned -= 1
        self._queue.release()

    async def run(self, fn, *, ready=None):
        disconnected = request_disconnected.get()
        # Waiting owns no thread. A disconnected queued mutation never starts;
        # an already running mutation keeps its lease through real completion.
        try:
            await self._queue.acquire(cancelled=disconnected, ready=ready)
        except asyncio.CancelledError:
            if disconnected is not None and disconnected.is_set():
                raise ToolRequestCancelled from None
            raise
        with self._ownership_lock:
            self._owned += 1
        lock = threading.Lock()
        started = cancelled = False

        def execute():
            nonlocal started
            with lock:
                if cancelled:
                    return None
                started = True
            try:
                if disconnected is not None and disconnected.is_set():
                    raise ToolRequestCancelled
                return fn()
            finally:
                # The worker owns admission until actual completion. A transport's
                # raw asyncio cancellation can bypass AnyIO's cancellation shield,
                # but must not free capacity while a Jira write is still running.
                self._release()

        try:
            return await anyio.to_thread.run_sync(execute, limiter=self.limiter)
        finally:
            with lock:
                if not started:
                    # Covers cancellation at dispatch/limiter checkpoints and a
                    # worker dequeuing this job after its caller was cancelled.
                    cancelled = True
                    self._release()
