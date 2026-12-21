"""Async Pub-Sub abstraction backed by Redis (plus an in-memory bus for unit tests)."""

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from fnmatch import fnmatch
from typing import Protocol

import redis.asyncio as aioredis
from pydantic import BaseModel


class EventBus(Protocol):
    """Protocol for publishing and subscribing to JSON events."""

    async def publish(self, channel: str, event: BaseModel | str) -> None: ...

    def subscribe(self, *channels: str) -> AsyncIterator[tuple[str, str]]: ...

    def psubscribe(self, pattern: str) -> AsyncIterator[tuple[str, str]]: ...

    async def close(self) -> None: ...


class RedisEventBus:
    """Redis Pub-Sub event bus built on redis.asyncio."""

    def __init__(self, redis_url: str) -> None:
        self.redis_url = redis_url
        self._client: aioredis.Redis = aioredis.from_url(
            redis_url, decode_responses=True
        )

    async def publish(self, channel: str, event: BaseModel | str) -> None:
        payload = event.model_dump_json() if isinstance(event, BaseModel) else event
        await self._client.publish(channel, payload)

    async def subscribe(self, *channels: str) -> AsyncIterator[tuple[str, str]]:
        pubsub = self._client.pubsub()
        await pubsub.subscribe(*channels)
        try:
            async for message in pubsub.listen():
                if message.get("type") == "message":
                    yield str(message["channel"]), str(message["data"])
        finally:
            await pubsub.unsubscribe(*channels)
            await pubsub.aclose()

    async def psubscribe(self, pattern: str) -> AsyncIterator[tuple[str, str]]:
        pubsub = self._client.pubsub()
        await pubsub.psubscribe(pattern)
        try:
            async for message in pubsub.listen():
                if message.get("type") == "pmessage":
                    yield str(message["channel"]), str(message["data"])
        finally:
            await pubsub.punsubscribe(pattern)
            await pubsub.aclose()

    async def ping(self) -> bool:
        return bool(await self._client.ping())

    async def close(self) -> None:
        await self._client.aclose()


class InMemoryEventBus:
    """Lightweight async Pub-Sub bus for deterministic offline testing."""

    def __init__(self) -> None:
        self._channel_queues: dict[str, list[asyncio.Queue[tuple[str, str]]]] = defaultdict(list)
        self._pattern_queues: dict[str, list[asyncio.Queue[tuple[str, str]]]] = defaultdict(list)

    async def publish(self, channel: str, event: BaseModel | str) -> None:
        payload = event.model_dump_json() if isinstance(event, BaseModel) else event
        for queue in list(self._channel_queues.get(channel, [])):
            await queue.put((channel, payload))
        for pattern, queues in list(self._pattern_queues.items()):
            if fnmatch(channel, pattern):
                for queue in list(queues):
                    await queue.put((channel, payload))

    async def subscribe(self, *channels: str) -> AsyncIterator[tuple[str, str]]:
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        for ch in channels:
            self._channel_queues[ch].append(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            for ch in channels:
                if queue in self._channel_queues[ch]:
                    self._channel_queues[ch].remove(queue)

    async def psubscribe(self, pattern: str) -> AsyncIterator[tuple[str, str]]:
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self._pattern_queues[pattern].append(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            if queue in self._pattern_queues[pattern]:
                self._pattern_queues[pattern].remove(queue)

    async def close(self) -> None:
        self._channel_queues.clear()
        self._pattern_queues.clear()
