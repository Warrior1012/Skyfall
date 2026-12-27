"""Bounded asynchronous media queues with explicit in-memory wiping."""
from __future__ import annotations

import asyncio
from collections import deque
from typing import Any


class RealtimeQueueError(RuntimeError):
    """A realtime queue is closed or cannot accept the supplied packet."""


class BoundedPacketQueue:
    """A byte- and item-bounded queue for packets exposing payload and wipe().

    Video producers may set drop_oldest=True to prefer current frames. Audio
    producers should leave it false and backpressure rather than silently lose
    arbitrary speech chunks. Closing the queue wipes all queued payloads.
    """

    def __init__(self, *, max_items: int, max_bytes: int):
        if type(max_items) is not int or not 1 <= max_items <= 64:
            raise RealtimeQueueError("max_items must be between 1 and 64.")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 64 * 1024 * 1024:
            raise RealtimeQueueError("max_bytes is outside the supported range.")
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._items: deque[Any] = deque()
        self._bytes = 0
        self._closed = False
        self._condition = asyncio.Condition()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def item_count(self) -> int:
        return len(self._items)

    @property
    def byte_count(self) -> int:
        return self._bytes

    @staticmethod
    def _validate_packet(packet: Any) -> int:
        payload = getattr(packet, "payload", None)
        wipe = getattr(packet, "wipe", None)
        if not isinstance(payload, bytearray) or not payload or not callable(wipe):
            raise RealtimeQueueError("Queue accepts only owned wipeable media packets.")
        return len(payload)

    async def put(self, packet: Any, *, drop_oldest: bool = False) -> None:
        size = self._validate_packet(packet)
        if size > self.max_bytes:
            packet.wipe()
            raise RealtimeQueueError("Packet exceeds the queue byte limit.")
        async with self._condition:
            while True:
                if self._closed:
                    packet.wipe()
                    raise RealtimeQueueError("Queue is closed.")
                over_capacity = (
                    len(self._items) >= self.max_items
                    or self._bytes + size > self.max_bytes
                )
                if not over_capacity:
                    self._items.append(packet)
                    self._bytes += size
                    self._condition.notify_all()
                    return
                if drop_oldest:
                    old = self._items.popleft()
                    self._bytes -= len(old.payload)
                    old.wipe()
                    continue
                await self._condition.wait()

    async def get(self):
        async with self._condition:
            while not self._items:
                if self._closed:
                    return None
                await self._condition.wait()
            packet = self._items.popleft()
            self._bytes -= len(packet.payload)
            self._condition.notify_all()
            return packet

    async def close(self) -> None:
        async with self._condition:
            self._closed = True
            while self._items:
                packet = self._items.popleft()
                try:
                    packet.wipe()
                finally:
                    self._bytes = max(0, self._bytes - len(packet.payload))
            self._condition.notify_all()


__all__ = ["BoundedPacketQueue", "RealtimeQueueError"]
