"""Small cancellable waiters; only admitted jobs allocate workers or payloads."""
import asyncio
import threading
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar


request_cancelled = ContextVar('ltm_request_cancelled', default=None)


class WorkQueue:
    def __init__(self, capacity, *, aging_seconds=5):
        self.capacity, self.aging_seconds = capacity, aging_seconds
        self.active = 0
        self._waiting = []
        self._lock = threading.Lock()
        self._first = None
        self._choose_at = 0

    @property
    def waiting(self):
        with self._lock:
            return len(self._waiting)

    async def acquire(self, *, priority=0, cancelled=None, ready=None):
        # No worker thread, SDK session, response graph or request body is
        # materialized while waiting. Aging prevents background starvation.
        ticket = (time.monotonic(), priority, object())
        with self._lock:
            self._waiting.append(ticket)
            self._choose_at = 0
        try:
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise asyncio.CancelledError()
                with self._lock:
                    now = time.monotonic()
                    if now >= self._choose_at:
                        self._first = min(self._waiting, key=lambda item: (
                            -1 if now - item[0] >= self.aging_seconds else item[1], item[0]))
                        self._choose_at = now + .1
                    if self._first is ticket and self.active < self.capacity and (ready is None or ready()):
                        self._waiting.remove(ticket)
                        self._choose_at = 0
                        self.active += 1
                        return
                await asyncio.sleep(.05)
        finally:
            with self._lock:
                if ticket in self._waiting:
                    self._waiting.remove(ticket)
                    self._choose_at = 0

    def release(self):
        with self._lock:
            self.active -= 1

    @asynccontextmanager
    async def slot(self, **kwargs):
        await self.acquire(**kwargs)
        try:
            yield
        finally:
            self.release()
