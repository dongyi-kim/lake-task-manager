"""Spool waiting input; bound the bytes retained by SDK requests independently of parsers."""
import asyncio
from collections import deque
import json
import tempfile
import threading

import anyio

from app.infra.resource_pressure import ResourceBusy, resource_pressure
from app.local_mcp.control_policy import CONTROL_METHODS, CONTROL_TOOLS
from app.local_mcp.envelope import routing_fields

MAX_REQUEST_BYTES = 16 * 1024 * 1024
CONTROL_BYTES = 4096


class PayloadTooLarge(ValueError):
    pass


class ClientLeft(Exception):
    pass


class PayloadBudget:
    def __init__(self, capacity=16, byte_limit=32 * 1024 * 1024):
        self.capacity, self.byte_limit = capacity, byte_limit
        self._lock = threading.Lock()
        self._waiting = deque()
        self.active = self.bytes = 0

    @property
    def waiting(self):
        with self._lock:
            return len(self._waiting)

    async def acquire(self, size, *, cancelled, control=False):
        cost = max(64 * 1024, size)
        waiter = object()
        with self._lock:
            self._waiting.append(waiter)
        try:
            while True:
                if cancelled.is_set():
                    raise ClientLeft()
                ready = True
                if not control:
                    try:
                        resource_pressure.check()
                    except ResourceBusy:
                        ready = False
                with self._lock:
                    if (ready and self._waiting[0] is waiter and self.active < self.capacity
                            and self.bytes + cost <= self.byte_limit):
                        self._waiting.popleft()
                        self.active += 1
                        self.bytes += cost
                        return cost
                await asyncio.sleep(.05)
        finally:
            with self._lock:
                if waiter in self._waiting:
                    self._waiting.remove(waiter)

    def release(self, cost):
        with self._lock:
            self.active -= 1
            self.bytes -= cost


class BufferedRequest:
    """Only a tiny control envelope stays in RAM before admission; other input spools."""
    def __init__(self, receive, limiter):
        self.original_receive, self.limiter = receive, limiter
        self.loop = asyncio.get_running_loop()
        self.disconnected = threading.Event()
        self.control = False
        self.method = self.tool = None
        self.size = self.sent = 0
        self.small = None
        self.file = self.watch = None
        self.on_disconnect = None
        self._io_lock = threading.Lock()

    async def collect(self):
        chunks = []
        while True:
            message = await self.original_receive()
            if message["type"] == "http.disconnect":
                raise ClientLeft()
            chunk = message.get("body", b"")
            self.size += len(chunk)
            if self.size > MAX_REQUEST_BYTES:
                raise PayloadTooLarge()
            if self.file is None:
                chunks.append(chunk)
                if self.size > CONTROL_BYTES:
                    self.file = tempfile.SpooledTemporaryFile(max_size=CONTROL_BYTES)
                    await self._io(self.file.write, b"".join(chunks))
                    chunks.clear()
            else:
                await self._io(self.file.write, chunk)
            if not message.get("more_body", False):
                break
        if self.file is None:
            self.small = b"".join(chunks)
            try:
                envelope = json.loads(self.small)
                if isinstance(envelope, dict):
                    self.method = envelope.get("method")
                    params = envelope.get("params")
                    self.tool = params.get("name") if isinstance(params, dict) else None
                    self.control = (self.method in CONTROL_METHODS or
                                    (self.method == "tools/call" and self.tool in CONTROL_TOOLS))
            except (ValueError, TypeError):
                pass  # The SDK reports malformed JSON after bounded admission.
        else:
            await self._io(self.file.seek, 0)
            self.method, self.tool = await self._io(routing_fields, self.file)
            await self._io(self.file.seek, 0)
        self.watch = asyncio.create_task(self._watch_disconnect())

    async def _io(self, operation, *args):
        def perform():
            with self._io_lock:
                return operation(*args)
        return await anyio.to_thread.run_sync(perform, limiter=self.limiter)

    async def _watch_disconnect(self):
        try:
            while True:
                message = await self.original_receive()
                if message["type"] == "http.disconnect":
                    self._left()
                    return message
                await asyncio.sleep(.05)
        except OSError:
            self._left()
            return {"type": "http.disconnect"}

    def _left(self):
        self.disconnected.set()
        if self.on_disconnect is not None:
            self.on_disconnect()

    async def receive(self):
        if self.disconnected.is_set():
            return {"type": "http.disconnect"}
        if self.sent < self.size or (not self.size and self.small is not None):
            if self.file is not None:
                data = await self._io(self.file.read, 64 * 1024)
            else:
                data, self.small = self.small, None
            self.sent += len(data)
            return {"type": "http.request", "body": data, "more_body": self.sent < self.size}
        return await asyncio.shield(self.watch)

    def close(self):
        if self.watch is not None:
            self.loop.call_soon_threadsafe(self.watch.cancel)
        if self.file is not None:
            with self._io_lock:
                self.file.close()
        self.small = None
        self.on_disconnect = None
