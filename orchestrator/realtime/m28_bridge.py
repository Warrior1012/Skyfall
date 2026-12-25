"""Thread-safe handoff from M28's synchronous LiveFrameLoop callback.

M28 releases each ScopedDesktopObservation immediately after its callback
returns. This bridge therefore waits until the M30 asyncio session has copied
the frame into its bounded queue. It must only be called from M28's worker
thread, never from the target asyncio event-loop thread.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
from threading import Event
from typing import Callable


class M28FrameHandoffError(RuntimeError):
    """M28 could not safely hand a scoped frame to the M30 session."""


def submit_scoped_frame_from_m28_callback(
    session,
    event_loop: asyncio.AbstractEventLoop,
    scoped_observation,
    *,
    context_snapshot=None,
    timeout_seconds: float = 5.0,
) -> bool:
    """Synchronously await M30 copying a scoped frame from an M28 worker thread.

    The coroutine is cancelled on timeout so the M28 callback never returns
    while an unbounded frame submission remains queued on the asyncio loop.
    Cancellation is safe because RealtimeSession wipes the owned packet if its
    queue submission is interrupted.
    """
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not 0.05 <= float(timeout_seconds) <= 10.0
    ):
        raise M28FrameHandoffError("Frame handoff timeout must be between 50 ms and 10 seconds.")
    if not isinstance(event_loop, asyncio.AbstractEventLoop) or event_loop.is_closed() or not event_loop.is_running():
        raise M28FrameHandoffError("The M30 asyncio event loop must be active.")
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is event_loop:
        raise M28FrameHandoffError(
            "M28 frame callbacks must run on a worker thread, not the M30 event-loop thread."
        )
    submit = getattr(session, "submit_scoped_frame", None)
    if not callable(submit):
        raise M28FrameHandoffError("A M30 RealtimeSession is required.")

    completion = Event()

    async def tracked_submit():
        try:
            if context_snapshot is None:
                return await submit(scoped_observation)
            return await submit(scoped_observation, context_snapshot=context_snapshot)
        finally:
            # This signal is set only after submit_scoped_frame has returned or
            # completed its CancelledError buffer-wipe path.
            completion.set()

    coroutine = tracked_submit()
    try:
        future = asyncio.run_coroutine_threadsafe(coroutine, event_loop)
    except Exception:
        coroutine.close()
        raise M28FrameHandoffError("Could not schedule the M28 frame handoff.") from None
    try:
        result = future.result(timeout=float(timeout_seconds))
    except FutureTimeoutError:
        future.cancel()
        # A concurrent Future becomes cancelled before its asyncio Task has
        # necessarily processed cancellation. Wait for the coroutine's finally
        # block so M28 cannot release the scoped pixels while M30 still reads.
        completion.wait()
        raise M28FrameHandoffError(
            "M30 frame handoff timed out; cancellation and buffer cleanup completed."
        ) from None
    except Exception:
        completion.wait()
        raise M28FrameHandoffError("M30 rejected the scoped frame handoff.") from None
    if result is not True:
        raise M28FrameHandoffError("M30 did not confirm ownership of the scoped frame.")
    return True


def make_m28_change_callback(
    session,
    event_loop: asyncio.AbstractEventLoop,
    *,
    context_provider: Callable | None = None,
    context_publisher: Callable | None = None,
    timeout_seconds: float = 5.0,
) -> Callable:
    """Build the synchronous M28 callback with optional same-frame M31 context.

    Context derivation runs on the same scoped frame before M30 takes ownership.
    A failed optional context build degrades to a frame without context; it
    never triggers a second capture or reuses context from another observation.
    """
    if context_provider is not None and not callable(context_provider):
        raise M28FrameHandoffError("M31 context_provider must be callable.")
    if context_publisher is not None and not callable(context_publisher):
        raise M28FrameHandoffError("M31 context_publisher must be callable.")

    def on_change(scoped_observation, _change) -> None:
        context_snapshot = None
        if context_provider is not None:
            try:
                context_snapshot = context_provider(scoped_observation)
                if context_snapshot is not None and context_publisher is not None:
                    context_publisher(context_snapshot, scoped_observation.observation)
            except Exception:
                context_snapshot = None
        submit_scoped_frame_from_m28_callback(
            session, event_loop, scoped_observation,
            context_snapshot=context_snapshot,
            timeout_seconds=timeout_seconds,
        )
    return on_change


__all__ = [
    "M28FrameHandoffError",
    "submit_scoped_frame_from_m28_callback",
    "make_m28_change_callback",
]
