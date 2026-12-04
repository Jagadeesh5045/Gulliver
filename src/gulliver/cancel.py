"""Stopping the engine when the MCP client cancels a tool call.

A tool call runs in a worker thread. When the client sends `notifications/cancelled`, the server stops waiting,
but the thread (and the query in the database) would run on. A CancelToken connects the two: engines opened
during the call attach themselves, and cancelling the token interrupts whatever they are running."""

from __future__ import annotations

import contextvars
import threading
from typing import Any

MESSAGE = "Cancelled by the client."


class CancelToken:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engines: list[Any] = []
        self.cancelled = False

    def attach(self, engine: Any) -> None:
        with self._lock:
            self._engines.append(engine)

    def detach(self, engine: Any) -> None:
        with self._lock:
            if engine in self._engines:
                self._engines.remove(engine)

    def cancel(self) -> None:
        """Mark the call as cancelled and interrupt every engine it has open. Safe from any thread."""
        with self._lock:
            self.cancelled = True
            engines = list(self._engines)
        for engine in engines:
            try:
                engine.interrupt()
            except Exception:  # best effort: a failed interrupt must not hide the cancellation
                pass


_CURRENT: contextvars.ContextVar[CancelToken | None] = contextvars.ContextVar("gulliver_cancel", default=None)


def current() -> CancelToken | None:
    return _CURRENT.get()


def use(token: CancelToken) -> contextvars.Token:
    """Make `token` the token of this context (worker threads started from it inherit it)."""
    return _CURRENT.set(token)


def reset(marker: contextvars.Token) -> None:
    _CURRENT.reset(marker)


def cancelled() -> bool:
    token = _CURRENT.get()
    return bool(token is not None and token.cancelled)
