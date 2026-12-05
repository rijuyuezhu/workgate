"""Bounded off-loop runner for synchronous executor filesystem operations.

Isolates blocking filesystem syscalls (recursive directory traversal, path
resolution, metadata reads, file edits) from the executor event loop and from
the default asyncio thread pool so stalled FUSE/network mounts cannot starve
control-plane polling or heartbeats.

A caller timeout cannot cancel an in-kernel blocking syscall (for example, a
FUSE getdents64 request). This runner therefore accounts for abandoned workers
until their underlying syscall actually returns, bounding total stuck threads
and failing fast when all worker slots are occupied by blocked operations.
"""

import asyncio
import contextvars
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, TypeVar

from ..errors import ExecutorOperationFailure

T = TypeVar("T")

DEFAULT_FS_MAX_WORKERS = 8
DEFAULT_FS_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class FilesystemRunnerStats:
    """Point-in-time worker slot accounting for diagnostics and tests."""

    max_workers: int
    in_flight: int
    stuck: int


def _consume_abandoned_future(future: Future[Any]) -> None:
    """Retrieve any late exception from an abandoned worker without logging noise."""
    if future.cancelled():
        return
    try:
        future.exception()
    except Exception:
        return


class BlockingFilesystemRunner:
    """Run synchronous filesystem work on a dedicated bounded thread pool."""

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_FS_MAX_WORKERS,
        timeout_s: float = DEFAULT_FS_TIMEOUT_S,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        self._max_workers = max_workers
        self._timeout_s = float(timeout_s)
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="workgate-fs",
        )
        self._lock = threading.Lock()
        self._in_flight = 0
        self._stuck = 0
        self._closed = False
        self._waiters: list[
            tuple[asyncio.AbstractEventLoop, asyncio.Event]
        ] = []

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    def stats(self) -> FilesystemRunnerStats:
        """Return current worker capacity, in-flight count, and stuck count."""
        with self._lock:
            return FilesystemRunnerStats(
                max_workers=self._max_workers,
                in_flight=self._in_flight,
                stuck=self._stuck,
            )

    def _wake_waiters_locked(
        self,
    ) -> list[tuple[asyncio.AbstractEventLoop, asyncio.Event]]:
        waiters = list(self._waiters)
        self._waiters.clear()
        return waiters

    @staticmethod
    def _notify_waiters(
        waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]],
    ) -> None:
        for loop, event in waiters:
            if not loop.is_closed():
                loop.call_soon_threadsafe(event.set)

    async def run(
        self,
        func: Callable[..., T],
        /,
        *args: Any,
        timeout_s: float | None = None,
        op: str | None = None,
        **kwargs: Any,
    ) -> T:
        """Execute a synchronous filesystem callable with bounded concurrency and deadline."""
        effective_timeout = (
            self._timeout_s if timeout_s is None else float(timeout_s)
        )
        if effective_timeout <= 0:
            raise ValueError("timeout_s must be > 0")
        op_label = f" ({op})" if op else ""
        deadline = time.monotonic() + effective_timeout
        loop = asyncio.get_running_loop()

        # Acquire a bounded worker slot without queuing behind fully stuck pools.
        while True:
            wait_event: asyncio.Event | None = None
            with self._lock:
                if self._closed:
                    raise ExecutorOperationFailure(
                        "filesystem_closed",
                        f"Executor filesystem runner is closed{op_label}",
                    )
                if self._in_flight < self._max_workers:
                    self._in_flight += 1
                    break
                if self._stuck >= self._max_workers:
                    raise ExecutorOperationFailure(
                        "filesystem_busy",
                        (
                            f"Executor filesystem workers are saturated{op_label} "
                            f"({self._stuck}/{self._max_workers} blocked in stalled I/O)"
                        ),
                    )
                wait_event = asyncio.Event()
                self._waiters.append((loop, wait_event))

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._remove_waiter(loop, wait_event)
                raise ExecutorOperationFailure(
                    "filesystem_timeout",
                    (
                        f"Filesystem operation{op_label} timed out waiting for "
                        f"an available worker after {effective_timeout:g}s"
                    ),
                )
            try:
                await asyncio.wait_for(wait_event.wait(), timeout=remaining)
            except TimeoutError:
                self._remove_waiter(loop, wait_event)
                raise ExecutorOperationFailure(
                    "filesystem_timeout",
                    (
                        f"Filesystem operation{op_label} timed out waiting for "
                        f"an available worker after {effective_timeout:g}s"
                    ),
                ) from None
            except asyncio.CancelledError:
                self._remove_waiter(loop, wait_event)
                raise

        state = {"done": False, "abandoned": False}
        ctx = contextvars.copy_context()

        def _worker() -> T:
            try:
                return ctx.run(func, *args, **kwargs)
            finally:
                with self._lock:
                    state["done"] = True
                    self._in_flight -= 1
                    if state["abandoned"]:
                        self._stuck -= 1
                    waiters = self._wake_waiters_locked()
                self._notify_waiters(waiters)

        try:
            cf_future: Future[T] = self._pool.submit(_worker)
        except BaseException:
            with self._lock:
                self._in_flight -= 1
                waiters = self._wake_waiters_locked()
            self._notify_waiters(waiters)
            raise

        cf_future.add_done_callback(_consume_abandoned_future)
        aio_future = asyncio.wrap_future(cf_future, loop=loop)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._mark_abandoned(state)
            raise ExecutorOperationFailure(
                "filesystem_timeout",
                (
                    f"Filesystem operation{op_label} timed out after "
                    f"{effective_timeout:g}s; underlying I/O may still be blocked"
                ),
            )
        try:
            return await asyncio.wait_for(
                asyncio.shield(aio_future), timeout=remaining
            )
        except TimeoutError:
            self._mark_abandoned(state)
            raise ExecutorOperationFailure(
                "filesystem_timeout",
                (
                    f"Filesystem operation{op_label} timed out after "
                    f"{effective_timeout:g}s; underlying I/O may still be blocked"
                ),
            ) from None
        except asyncio.CancelledError:
            self._mark_abandoned(state)
            raise

    def _mark_abandoned(self, state: dict[str, bool]) -> None:
        waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        with self._lock:
            if not state["done"] and not state["abandoned"]:
                state["abandoned"] = True
                self._stuck += 1
                if self._stuck >= self._max_workers:
                    waiters = self._wake_waiters_locked()
        if waiters:
            self._notify_waiters(waiters)

    def _remove_waiter(
        self, loop: asyncio.AbstractEventLoop, event: asyncio.Event
    ) -> None:
        with self._lock:
            self._waiters = [
                pair
                for pair in self._waiters
                if pair[0] is not loop or pair[1] is not event
            ]

    def close(self) -> None:
        """Stop accepting new work without blocking on hung kernel syscalls."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            waiters = self._wake_waiters_locked()
        self._notify_waiters(waiters)
        self._pool.shutdown(wait=False, cancel_futures=True)
