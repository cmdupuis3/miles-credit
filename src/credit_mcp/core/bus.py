"""In-process wakeups for event subscribers.

Events themselves live in the cache (``events`` table, local ``seq``). Subscribers read ``seq > last`` from the
cache; the bus only wakes them early. Subscribers also poll every 0.5 s so events written by another process sharing
the cache reach them (CONTRACTS "Processes and ownership").
"""

from __future__ import annotations

import asyncio
import contextlib

POLL_S = 0.5


class Notifier:
    def __init__(self) -> None:
        self._event = asyncio.Event()
        self.version = 0

    def notify(self) -> None:
        self.version += 1
        ev, self._event = self._event, asyncio.Event()
        ev.set()

    async def wait(self, timeout: float = POLL_S) -> bool:
        """Wait for a notification or ``timeout``. True when notified."""
        ev = self._event
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(ev.wait(), timeout)
            return True
        return False
