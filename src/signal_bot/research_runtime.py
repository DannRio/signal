"""Cooperative ownership checks for long, synchronous research calculations.

The background heartbeat covers blocking work; checkpoints inside calculation
loops also renew the same fenced lease. Neither path can revive an expired
lease or acquire another worker's ownership.
"""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_checkpoint: ContextVar[Callable[[], None] | None] = ContextVar(
    "signal_research_checkpoint", default=None,
)


@contextmanager
def research_context(callback: Callable[[], None]) -> Iterator[None]:
    token = _checkpoint.set(callback)
    try:
        yield
    finally:
        _checkpoint.reset(token)


def research_checkpoint() -> None:
    callback = _checkpoint.get()
    if callback is not None:
        callback()


class ResearchOwnership:
    """One campaign owner, with throttled and serialized lease renewal."""

    def __init__(self, lease: Any, *, renewal_interval: float = 5.0,
                 clock: Callable[[], float] | None = None) -> None:
        if (isinstance(renewal_interval, bool) or not math.isfinite(renewal_interval)
                or not 0 < renewal_interval < lease.lease_seconds):
            raise ValueError("Research renewal interval must be positive and shorter than the lease.")
        self.lease = lease
        self.renewal_interval = renewal_interval
        self.clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_renewal = 0.0
        self._failure: Exception | None = None

    def __enter__(self) -> ResearchOwnership:
        self.lease.acquire()
        self._last_renewal = self.clock()
        try:
            self._start_heartbeat()
        except BaseException as exc:
            self._stopped.set()
            try:
                self.lease.release()
            except Exception as cleanup_error:
                exc.add_note(f"Research lease cleanup also failed: {cleanup_error}")
            raise
        return self

    def _start_heartbeat(self) -> None:
        self._thread = threading.Thread(target=self._heartbeat, name="research-lease", daemon=True)
        self._thread.start()

    def _heartbeat(self) -> None:
        while not self._stopped.wait(self.renewal_interval):
            try:
                self.checkpoint()
            except Exception:
                # checkpoint retains the actual cause for the foreground worker.
                return

    def _raise_if_failed(self) -> None:
        if self._failure is not None:
            # Keep the callback module independent of monitoring/storage imports.
            from .monitoring import MonitorLeaseLost

            raise MonitorLeaseLost(
                f"Research lease renewal failed: {type(self._failure).__name__}: {self._failure}"
            ) from self._failure

    def checkpoint(self, *, force: bool = False) -> None:
        self._raise_if_failed()
        if not force and self.clock() - self._last_renewal < self.renewal_interval:
            return
        with self._lock:
            self._raise_if_failed()
            # Another thread may have renewed while this caller waited.
            if not force and self.clock() - self._last_renewal < self.renewal_interval:
                return
            try:
                self.lease.renew()
            except Exception as exc:
                self._failure = exc
                self._raise_if_failed()
            self._last_renewal = self.clock()

    def assert_current(self) -> None:
        self.checkpoint(force=True)

    def __exit__(self, exc_type: Any, exc: BaseException | None, traceback: Any) -> None:
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        try:
            self.lease.release()
        except Exception as cleanup_error:
            if exc is None:
                raise
            exc.add_note(f"Research lease cleanup also failed: {cleanup_error}")
