"""Tracked fire-and-forget asyncio tasks (RUF006-safe).

CPython's event loop only holds weak references to ``asyncio.Task`` objects, so
a bare ``asyncio.create_task(coro)`` whose return value is discarded can be
garbage-collected mid-execution and silently lose unhandled exceptions.

All fire-and-forget background tasks in ``hiveweave`` should route through
:func:`spawn_background_task`, which:
  1. Keeps a strong reference in ``_BACKGROUND_TASKS`` until completion;
  2. Automatically removes the reference via ``add_done_callback``;
  3. Logs any unhandled non-cancellation exception so failures never vanish.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

import structlog

log = structlog.get_logger(__name__)

_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _on_task_done(task: asyncio.Task[Any]) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        log.warning(
            "background_task_unhandled_exception",
            task_name=task.get_name(),
            error=str(exc),
            error_type=type(exc).__name__,
        )


def spawn_background_task(
    coro: Coroutine[Any, Any, Any],
    *,
    name: str | None = None,
) -> asyncio.Task[Any]:
    """Schedule ``coro`` as a strongly-referenced background task."""
    task = asyncio.create_task(coro, name=name)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_on_task_done)
    return task
