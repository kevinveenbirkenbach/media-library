import threading
from collections import Counter
from collections.abc import Callable

import anyio
from fastapi.responses import PlainTextResponse

from media_library import health, sources

WAIT_SECONDS = 10
POLL_SECONDS = 0.05
HEALTH_METHODS = ("GET", "HEAD")


class Shares:
    def __init__(self, total: int, per_key: int, waiting: int) -> None:
        """Args:
            total: slots taken at once over all keys.
            per_key: slots one key takes at once.
            waiting: calls of wait() one key has open at once; more get no slot.
        """
        self.total, self.per_key, self.waiting_limit = total, per_key, waiting
        self.held: Counter[str] = Counter()
        self.waiting: Counter[str] = Counter()
        self.lock = threading.Lock()

    async def wait(self, key: str, seconds: float) -> bool:
        with self.lock:
            if self.waiting[key] >= self.waiting_limit:
                return False
            self.waiting[key] += 1
        try:
            with anyio.move_on_after(seconds):
                while not self.take(key):
                    await anyio.sleep(POLL_SECONDS)
                return True
            return False
        finally:
            with self.lock:
                self.waiting[key] -= 1
                if not self.waiting[key]:
                    del self.waiting[key]

    def take(self, key: str) -> bool:
        with self.lock:
            if self.held.total() >= self.total or self.held[key] >= self.per_key:
                return False
            self.held[key] += 1
            return True

    def give(self, key: str) -> None:
        with self.lock:
            self.held[key] -= 1
            if not self.held[key]:
                del self.held[key]


class InFlight:
    def __init__(self, app, shares: Shares, key: Callable[[dict], str]) -> None:
        """Args:
            app: the wrapped ASGI application.
            shares: HTTP requests handled at once, counted from a complete request head, in total and per key; up to
                its waiting more of a key wait WAIT_SECONDS for a slot, the rest get 503. Every message a request
                sends must leave within sources.SEND_SECONDS. A HEALTH_METHODS request for health.PATH gets a constant
                health.BODY without a slot, so a full pool never fails the container healthcheck.
            key: the admission key of a request scope.
        """
        self.app, self.shares, self.key = app, shares, key

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def bounded(message) -> None:
            with anyio.fail_after(sources.SEND_SECONDS):
                await send(message)

        if scope["path"] == health.PATH and scope["method"] in HEALTH_METHODS:
            await PlainTextResponse(health.BODY)(scope, receive, bounded)
            return
        key = self.key(scope)
        if not await self.shares.wait(key, WAIT_SECONDS):
            await PlainTextResponse("too many requests at once, try again", status_code=503)(scope, receive, bounded)
            return
        try:
            await self.app(scope, receive, bounded)
        finally:
            self.shares.give(key)
