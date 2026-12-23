"""Background task scheduler that keeps GTK4 UI responsive and thread-safe."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from gi.repository import GLib

logger = logging.getLogger(__name__)


class AsyncTaskRunner:
    """Runs blocking network calls on worker threads and dispatches results on GLib main loop.

    Features:
    - Key-based deduplication to prevent overlapping identical refreshes.
    - Key-based generation tracking to drop stale responses automatically.
    - Graceful shutdown so callbacks never fire after window destruction.
    """

    def __init__(self, max_workers: int = 4) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="shadowcast-io",
        )
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._generations: dict[str, int] = {}
        self._shutdown = False

    def is_running(self, key: str) -> bool:
        with self._lock:
            return key in self._in_flight

    def invalidate(self, key: str) -> None:
        """Advance the generation counter so any pending result for *key* is ignored."""
        with self._lock:
            self._generations[key] = self._generations.get(key, 0) + 1

    def submit(
        self,
        fn: Callable[[], Any],
        on_success: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[BaseException], None]] = None,
        on_finally: Optional[Callable[[], None]] = None,
        *,
        key: Optional[str] = None,
        deduplicate: bool = True,
        stale_key: Optional[str] = None,
    ) -> bool:
        """Submit *fn* to run off the GTK main thread.

        Returns False if skipped because the runner is shut down or *key* is already running
        (when ``deduplicate=True``).
        """
        track_stale = stale_key if stale_key is not None else key
        with self._lock:
            if self._shutdown:
                return False
            if key and deduplicate and key in self._in_flight:
                return False
            if key:
                self._in_flight.add(key)
            generation: Optional[int] = None
            if track_stale:
                generation = self._generations.get(track_stale, 0) + 1
                self._generations[track_stale] = generation

        def _worker() -> None:
            result: Any = None
            error: Optional[BaseException] = None
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001 - marshal back to main loop
                error = exc
            finally:
                with self._lock:
                    if key:
                        self._in_flight.discard(key)
                    is_shutdown = self._shutdown

            if is_shutdown:
                return

            def _deliver() -> bool:
                with self._lock:
                    if self._shutdown:
                        return GLib.SOURCE_REMOVE
                    still_stale = (
                        track_stale is not None
                        and generation is not None
                        and self._generations.get(track_stale) != generation
                    )
                if not still_stale:
                    if error is not None:
                        if on_error is not None:
                            on_error(error)
                        else:
                            logger.error("Unhandled background task error: %s", error)
                    elif on_success is not None:
                        on_success(result)
                if on_finally is not None:
                    on_finally()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_deliver)

        try:
            self._executor.submit(_worker)
        except RuntimeError:
            with self._lock:
                if key:
                    self._in_flight.discard(key)
            return False
        return True

    def shutdown(self) -> None:
        """Stop accepting new tasks and suppress all future UI callbacks."""
        with self._lock:
            self._shutdown = True
            self._in_flight.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)
