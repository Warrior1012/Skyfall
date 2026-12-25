"""Single-use M30 session lifecycle for bounded multimodal providers."""
from __future__ import annotations

import asyncio
import inspect
import time
from typing import Callable
from uuid import uuid4

from ..action_contract import DesktopObservation, TaskState
from ..perception.capture import ScopedDesktopObservation
from ..secret_vault import contains_credential_material
from .contracts import (
    ProviderEvent, ProviderEventKind, ProviderMode, RealtimeAudioPacket,
    RealtimeBudgetGuard, RealtimeFramePacket, RealtimeProvider,
    RealtimeSessionConfig, RealtimeSessionState,
)
from .context import RealtimeContextError, RealtimeContextSnapshot
from .policy_bridge import RealtimePolicyBridge, RealtimePolicyBridgeError
from .queues import BoundedPacketQueue, RealtimeQueueError


class RealtimeSessionError(RuntimeError):
    """Realtime session startup, transport, privacy, or lifecycle failure."""


_AUDIO_CONSENT_PHRASE = "I AUTHORIZE MICROPHONE STREAMING FOR THIS SESSION"
_CLOUD_CONSENT_PHRASE = "I AUTHORIZE CLOUD STREAMING FOR THIS SESSION"
_PROVIDER_SEND_TIMEOUT_SECONDS = 5.0


class RealtimeSession:
    """Owns bounded queues and lifecycle; it never captures devices or dispatches UI.

    The caller must obtain typed user consent before calling start(). The device
    adapter must not open a microphone until start() succeeds and audio_enabled
    is true. Screen frames are accepted only as M22 ScopedDesktopObservation
    instances for the exact configured PID:HWND target.
    """

    def __init__(
        self, *, config: RealtimeSessionConfig, provider: RealtimeProvider,
        task_controller, policy_bridge: RealtimePolicyBridge | None = None,
        budget_guard: RealtimeBudgetGuard | None = None,
        cloud_frame_authorizer: Callable[[ScopedDesktopObservation], bool] | None = None,
        cloud_audio_authorizer: Callable[[RealtimeAudioPacket], bool] | None = None,
        cloud_context_authorizer: Callable[[RealtimeContextSnapshot], bool] | None = None,
        on_event: Callable | None = None,
    ):
        if not isinstance(config, RealtimeSessionConfig):
            raise RealtimeSessionError("A typed realtime session config is required.")
        if not callable(getattr(provider, "connect", None)) or not callable(getattr(provider, "send_frame", None)) or not callable(getattr(provider, "send_audio", None)) or not callable(getattr(provider, "receive_events", None)) or not callable(getattr(provider, "close", None)):
            raise RealtimeSessionError("Provider does not implement the async realtime transport contract.")
        if type(getattr(provider, "is_local", None)) is not bool:
            raise RealtimeSessionError("Provider must declare whether it is local.")
        if config.provider_mode == ProviderMode.LOCAL and provider.is_local is not True:
            raise RealtimeSessionError("PRIVATE/local mode refuses a remote provider.")
        if config.provider_mode == ProviderMode.CLOUD and provider.is_local is not False:
            raise RealtimeSessionError("Cloud mode requires an explicitly remote provider.")
        if not callable(getattr(task_controller, "check", None)) or not callable(getattr(task_controller, "cancel", None)):
            raise RealtimeSessionError("The existing V4 TaskController is required.")
        if policy_bridge is not None and not isinstance(policy_bridge, RealtimePolicyBridge):
            raise RealtimeSessionError("policy_bridge must be the V4 realtime policy bridge.")
        if config.provider_mode == ProviderMode.CLOUD:
            if (
                budget_guard is None
                or not callable(getattr(budget_guard, "reserve_session", None))
                or not callable(getattr(budget_guard, "record_usage", None))
                or not callable(getattr(budget_guard, "close_session", None))
            ):
                raise RealtimeSessionError("Cloud mode requires a persistent monthly budget guard with reservation settlement.")
            if not callable(cloud_frame_authorizer):
                raise RealtimeSessionError("Cloud mode requires a trusted non-sensitive-frame authorizer.")
            if config.audio_enabled and not callable(cloud_audio_authorizer):
                raise RealtimeSessionError("Cloud microphone streaming requires a trusted non-sensitive-audio authorizer.")
            if not config.audio_enabled and cloud_audio_authorizer is not None:
                raise RealtimeSessionError("Cloud audio authorization is unnecessary when microphone streaming is disabled.")
        elif (
            cloud_frame_authorizer is not None
            or cloud_audio_authorizer is not None
            or cloud_context_authorizer is not None
        ):
            raise RealtimeSessionError("Cloud media/context authorization is not used in PRIVATE/local mode.")
        if cloud_context_authorizer is not None and not callable(cloud_context_authorizer):
            raise RealtimeSessionError("Cloud context authorizer must be a trusted callable.")
        self.config = config
        self.session_id = uuid4().hex
        self._budget_reserved = False
        self.provider = provider
        self.task_controller = task_controller
        self.policy_bridge = policy_bridge
        self.budget_guard = budget_guard
        self.cloud_frame_authorizer = cloud_frame_authorizer
        self.cloud_audio_authorizer = cloud_audio_authorizer
        self.cloud_context_authorizer = cloud_context_authorizer
        self.on_event = on_event
        self._frame_queue = BoundedPacketQueue(
            max_items=config.frame_queue_items, max_bytes=config.frame_queue_bytes,
        )
        self._audio_queue = BoundedPacketQueue(
            max_items=config.audio_queue_items, max_bytes=config.audio_queue_bytes,
        )
        self._state = RealtimeSessionState.CREATED
        self._lock = asyncio.Lock()
        self._closed_event = asyncio.Event()
        self._cleanup_task = None
        self._startup_task = None
        self._worker_task = None
        self._deadline_task = None
        self._task_guard_task = None
        self._latest_observation: DesktopObservation | None = None
        self._provider_text_tail = ""
        self._accepted_frames = 0
        self._audio_consent_granted = False
        self._closing = False
        self._failed = False
        self._failure_code = ""

    @property
    def state(self) -> RealtimeSessionState:
        return self._state

    @property
    def accepted_frames(self) -> int:
        return self._accepted_frames

    async def start(
        self, *, confirmation: str,
        audio_consent: str | None = None,
        cloud_consent: str | None = None,
    ) -> None:
        """Start only after the host UI has collected typed consent."""
        async with self._lock:
            if self._state != RealtimeSessionState.CREATED:
                raise RealtimeSessionError("Realtime sessions are single-use and cannot be restarted.")
            self._state = RealtimeSessionState.STARTING
        if confirmation != "YES":
            self._state = RealtimeSessionState.FAILED
            raise RealtimeSessionError("Typed YES is required to start a realtime session.")
        if self.config.audio_enabled and audio_consent != _AUDIO_CONSENT_PHRASE:
            self._state = RealtimeSessionState.FAILED
            raise RealtimeSessionError("Explicit microphone-streaming consent is required.")
        if not self.config.audio_enabled and audio_consent is not None:
            self._state = RealtimeSessionState.FAILED
            raise RealtimeSessionError("Audio consent was supplied for a session with audio disabled.")
        self._audio_consent_granted = self.config.audio_enabled
        if self.config.provider_mode == ProviderMode.CLOUD:
            if cloud_consent != _CLOUD_CONSENT_PHRASE:
                self._state = RealtimeSessionState.FAILED
                raise RealtimeSessionError("Explicit cloud-streaming consent is required.")
            try:
                reserved = self.budget_guard.reserve_session(
                    session_id=self.session_id,
                    provider_id=self.config.provider_id,
                    monthly_cap_usd=self.config.monthly_budget_usd,
                    session_cap_usd=self.config.max_session_cost_usd,
                )
            except Exception:
                reserved = False
            if reserved is not True:
                self._state = RealtimeSessionState.FAILED
                raise RealtimeSessionError("Monthly cloud budget reservation failed; cloud session remains blocked.")
            self._budget_reserved = True
        elif cloud_consent is not None:
            self._state = RealtimeSessionState.FAILED
            raise RealtimeSessionError("Cloud consent is not accepted in PRIVATE/local mode.")

        self._startup_task = asyncio.current_task()
        try:
            self.task_controller.check()
            if self._state != RealtimeSessionState.STARTING or self._closing:
                raise RealtimeSessionError("Realtime session was stopped before provider connection.")
            await asyncio.wait_for(self.provider.connect(self.config), timeout=10.0)
            async with self._lock:
                if self._state != RealtimeSessionState.STARTING or self._closing:
                    startup_cancelled = True
                else:
                    startup_cancelled = False
                    self._startup_task = None
                    self._state = RealtimeSessionState.RUNNING
                    self._worker_task = asyncio.create_task(
                        self._run_workers(), name="skyfall-m30-provider-workers",
                    )
                    self._deadline_task = asyncio.create_task(
                        self._duration_guard(), name="skyfall-m30-duration-guard",
                    )
                    self._task_guard_task = asyncio.create_task(
                        self._task_controller_guard(), name="skyfall-m30-task-guard",
                    )
            if startup_cancelled:
                raise RealtimeSessionError("Realtime session was stopped during provider connection.")
        except asyncio.CancelledError:
            if self._closing:
                raise RealtimeSessionError("Realtime session was stopped during startup.") from None
            self._failed = True
            self._failure_code = "startup_cancelled"
            await asyncio.shield(self.stop(reason=self._failure_code, preserve_failure=True))
            raise
        except Exception:
            if self._closing:
                await self._closed_event.wait()
                raise RealtimeSessionError("Realtime session was stopped during startup.") from None
            self._failed = True
            self._failure_code = "provider_connect_failed"
            await self.stop(reason=self._failure_code, preserve_failure=True)
            raise RealtimeSessionError("Realtime provider connection failed; session stopped.") from None

    async def submit_scoped_frame(
        self, scoped: ScopedDesktopObservation, *,
        context_snapshot: RealtimeContextSnapshot | None = None,
    ) -> bool:
        """Copy one approved scoped frame plus optional same-observation M31 context."""

        if self._state != RealtimeSessionState.RUNNING or self._closing:
            raise RealtimeSessionError("Realtime session is not running.")
        try:
            self.task_controller.check()
        except Exception:
            raise RealtimeSessionError("V4 task control no longer authorizes media submission.") from None
        if not isinstance(scoped, ScopedDesktopObservation):
            raise RealtimeSessionError("Only M22 ScopedDesktopObservation frames are accepted.")
        if not scoped.is_fresh() or scoped.frame is None:
            raise RealtimeSessionError("A fresh scoped frame is required.")
        observation = scoped.observation
        if observation.window.window_id != self.config.target_window_id:
            raise RealtimeSessionError("Frame target does not match the pinned PID:HWND.")
        if self.config.provider_mode == ProviderMode.CLOUD:
            try:
                cloud_safe = self.cloud_frame_authorizer(scoped)
            except Exception:
                cloud_safe = False
            if cloud_safe is not True:
                raise RealtimeSessionError("Cloud frame was not explicitly authorized as non-sensitive by the host.")
        frame = scoped.frame
        if (
            getattr(frame, "ndim", None) != 3
            or getattr(frame, "shape", None) is None
            or len(frame.shape) != 3 or frame.shape[2] != 3
            or getattr(getattr(frame, "dtype", None), "name", None) != "uint8"
            or not bool(getattr(getattr(frame, "flags", None), "c_contiguous", False))
        ):
            raise RealtimeSessionError("Scoped frame must be a uint8 BGR image.")
        height, width = int(frame.shape[0]), int(frame.shape[1])
        size = int(getattr(frame, "nbytes", 0))
        if size <= 0 or size > self.config.max_frame_packet_bytes:
            raise RealtimeSessionError("Scoped frame exceeds the configured frame byte limit.")
        if self._accepted_frames >= self.config.max_frames:
            raise RealtimeSessionError("Session frame limit reached.")
        captured = float(scoped.captured_monotonic)
        expires = min(
            captured + 5.0,
            observation.observed_monotonic + observation.ttl_seconds,
        )
        if expires <= time.monotonic():
            raise RealtimeSessionError("Scoped frame expired before it could be queued.")
        context_payload = None
        if context_snapshot is not None:
            if isinstance(context_snapshot, RealtimeContextSnapshot):
                try:
                    context_snapshot.validate_against(observation)
                    if context_snapshot.expires_monotonic <= expires:
                        context_payload = context_snapshot.prompt_payload()
                        if self.config.provider_mode == ProviderMode.CLOUD:
                            # Cloud UIA/OCR labels are a separate export surface
                            # from frame pixels and need their own trusted gate.
                            context_payload = context_snapshot.prompt_payload(
                                external=True,
                                external_authorizer=self.cloud_context_authorizer,
                            )
                except Exception:
                    # Stale/mismatched/unauthorized context is dropped. The
                    # independently authorized scoped frame may still proceed.
                    context_payload = None
            else:
                raise RealtimeSessionError("M31 context must be a typed RealtimeContextSnapshot.")

        payload = None
        try:
            payload = bytearray(memoryview(frame).cast("B"))
            packet = RealtimeFramePacket(
                payload=payload, width=width, height=height,
                observation_id=observation.observation_id,
                window_id=observation.window.window_id,
                fingerprint=observation.fingerprint,
                captured_monotonic=captured,
                expires_monotonic=expires,
                context_payload=context_payload,
            )
            await self._frame_queue.put(packet, drop_oldest=True)
        except asyncio.CancelledError:
            if payload is not None:
                payload[:] = bytes(len(payload))
            raise
        except (RealtimeQueueError, ValueError, TypeError):
            if payload is not None:
                payload[:] = bytes(len(payload))
            raise RealtimeSessionError("Scoped frame could not enter the bounded frame queue.") from None
        self._latest_observation = observation
        self._accepted_frames += 1
        return True

    async def submit_audio(
        self, audio: bytes | bytearray | memoryview, *,
        sample_rate: int, channels: int = 1,
    ) -> bool:
        """Accept PCM16 only after the session was configured and consented for audio."""
        if self._state != RealtimeSessionState.RUNNING or self._closing:
            raise RealtimeSessionError("Realtime session is not running.")
        try:
            self.task_controller.check()
        except Exception:
            raise RealtimeSessionError("V4 task control no longer authorizes audio submission.") from None
        if not self.config.audio_enabled or not self._audio_consent_granted:
            raise RealtimeSessionError("Microphone streaming is disabled or not consented.")
        try:
            view = memoryview(audio)
            if view.nbytes <= 0 or view.nbytes > self.config.max_audio_packet_bytes:
                raise RealtimeSessionError("Audio packet size is outside the configured limit.")
            now = time.monotonic()
            packet = RealtimeAudioPacket(
                payload=bytearray(view), sample_rate=sample_rate,
                channels=channels, captured_monotonic=now,
                expires_monotonic=now + 5.0,
            )
            if self.config.provider_mode == ProviderMode.CLOUD:
                try:
                    cloud_safe = self.cloud_audio_authorizer(packet)
                except Exception:
                    cloud_safe = False
                if cloud_safe is not True:
                    packet.wipe()
                    raise RealtimeSessionError(
                        "Cloud audio was not explicitly authorized as non-sensitive by the host."
                    )
            await self._audio_queue.put(packet, drop_oldest=False)
        except asyncio.CancelledError:
            if "packet" in locals():
                packet.wipe()
            raise
        except RealtimeSessionError:
            raise
        except (TypeError, ValueError, RealtimeQueueError):
            raise RealtimeSessionError("Audio packet is invalid or the bounded queue is unavailable.") from None
        return True

    async def stop(self, *, reason: str = "user_stop", preserve_failure: bool = False) -> None:
        """Request one shielded cleanup operation shared by all Stop callers."""
        current = asyncio.current_task()
        async with self._lock:
            if self._closed_event.is_set():
                return
            if self._cleanup_task is None:
                was_failed = (
                    self._failed
                    or self._state == RealtimeSessionState.FAILED
                    or preserve_failure
                )
                self._state = RealtimeSessionState.STOPPING
                self._closing = True
                self._cleanup_task = asyncio.create_task(
                    self._cleanup(reason=reason, was_failed=was_failed, initiator=current),
                    name="skyfall-m30-cleanup",
                )
            cleanup_task = self._cleanup_task
        # Cancelling the UI/startup caller must not cancel the actual cleanup.
        await asyncio.shield(cleanup_task)

    async def _cleanup(self, *, reason: str, was_failed: bool, initiator) -> None:
        """Close queues/provider once; do not await the task that initiated Stop."""
        for task in (self._startup_task, self._deadline_task, self._worker_task, self._task_guard_task):
            if task is not None and task is not initiator and not task.done():
                task.cancel()
        try:
            try:
                await self._frame_queue.close()
            except Exception:
                was_failed = True
            try:
                await self._audio_queue.close()
            except Exception:
                was_failed = True

            for task in (self._startup_task, self._worker_task, self._deadline_task, self._task_guard_task):
                if task is not None and task is not initiator:
                    try:
                        await asyncio.gather(task, return_exceptions=True)
                    except Exception:
                        was_failed = True
            try:
                await asyncio.wait_for(self.provider.close(), timeout=5.0)
            except Exception:
                was_failed = True
                self._failure_code = "provider_close_failed"
            if self._budget_reserved:
                try:
                    self.budget_guard.close_session(
                        session_id=self.session_id,
                        provider_id=self.config.provider_id,
                    )
                except Exception:
                    was_failed = True
                    self._failure_code = "budget_settlement_failed"
                finally:
                    self._budget_reserved = False

            self._startup_task = None
            self._latest_observation = None
            self._provider_text_tail = ""
            state_value = getattr(getattr(self.task_controller, "state", None), "value", None)
            terminal = {
                TaskState.CANCELLED.value, TaskState.COMPLETED.value,
                TaskState.PAUSED.value, TaskState.TAKEN_OVER.value,
                TaskState.OUTCOME_UNKNOWN.value, TaskState.FAILED.value,
            }
            if state_value not in terminal:
                try:
                    self.task_controller.cancel(reason[:200])
                except Exception:
                    was_failed = True
        finally:
            self._failed = was_failed
            self._state = RealtimeSessionState.FAILED if was_failed else RealtimeSessionState.STOPPED
            self._closed_event.set()

    async def _duration_guard(self) -> None:
        await asyncio.sleep(self.config.max_duration_seconds)
        await self.stop(reason="session_duration_limit")

    async def _task_controller_guard(self) -> None:
        """Stop media transport promptly when V4 task control is interrupted."""
        while not self._closing:
            try:
                self.task_controller.check()
            except Exception:
                state_value = getattr(getattr(self.task_controller, "state", None), "value", None)
                normal_interruption = state_value in {
                    TaskState.PAUSED.value, TaskState.TAKEN_OVER.value,
                    TaskState.CANCELLED.value, TaskState.COMPLETED.value,
                    TaskState.OUTCOME_UNKNOWN.value, TaskState.FAILED.value,
                }
                if not normal_interruption:
                    self._failed = True
                    self._failure_code = "task_controller_guard_failed"
                await self.stop(
                    reason=f"task_controller_{state_value or 'unavailable'}",
                    preserve_failure=not normal_interruption,
                )
                return
            await asyncio.sleep(0.1)

    async def _notify(self, event) -> None:
        if self.on_event is None:
            return
        result = self.on_event(event)
        if inspect.isawaitable(result):
            await result

    async def _send_frames(self) -> None:
        while True:
            packet = await self._frame_queue.get()
            if packet is None:
                return
            try:
                if packet.is_expired():
                    continue
                self.task_controller.check()
                await asyncio.wait_for(
                    self.provider.send_frame(packet),
                    timeout=_PROVIDER_SEND_TIMEOUT_SECONDS,
                )
            finally:
                packet.wipe()

    async def _send_audio(self) -> None:
        while True:
            packet = await self._audio_queue.get()
            if packet is None:
                return
            try:
                if packet.is_expired():
                    continue
                self.task_controller.check()
                await asyncio.wait_for(
                    self.provider.send_audio(packet),
                    timeout=_PROVIDER_SEND_TIMEOUT_SECONDS,
                )
            finally:
                packet.wipe()

    async def _receive_events(self) -> None:
        stream = self.provider.receive_events()
        if inspect.isawaitable(stream):
            stream = await stream
        if not hasattr(stream, "__aiter__"):
            raise RealtimeSessionError("Provider did not return an async event stream.")
        async for event in stream:
            if self._closing:
                if isinstance(event, ProviderEvent):
                    event.wipe()
                return
            if not isinstance(event, ProviderEvent):
                raise RealtimeSessionError("Provider emitted an untyped event.")
            try:
                if event.kind in {ProviderEventKind.TEXT_DELTA, ProviderEventKind.TRANSCRIPT}:
                    screened_text = self._provider_text_tail + event.text
                    if contains_credential_material(screened_text):
                        raise RealtimeSessionError("Credential-like provider text was blocked by the M21 tripwire.")
                    self._provider_text_tail = screened_text[-512:]
                if event.kind == ProviderEventKind.TOOL_CALL:
                    if self.policy_bridge is None or self._latest_observation is None:
                        raise RealtimeSessionError("Tool call lacks the configured V4 policy bridge or fresh observation.")
                    try:
                        review = self.policy_bridge.review_tool_call(
                            event.tool_call, self._latest_observation,
                        )
                    except RealtimePolicyBridgeError:
                        raise RealtimeSessionError("Provider tool call was rejected by V4 policy review.") from None
                    await self._notify(review)
                elif event.kind == ProviderEventKind.USAGE:
                    if self.config.provider_mode != ProviderMode.CLOUD or self.budget_guard is None:
                        raise RealtimeSessionError("Unexpected provider usage event in a local session.")
                    try:
                        within_budget = self.budget_guard.record_usage(
                            session_id=self.session_id,
                            provider_id=self.config.provider_id,
                            cost_usd=event.cost_usd,
                        )
                    except Exception:
                        within_budget = False
                    if within_budget is not True:
                        raise RealtimeSessionError("Cloud usage reached or exceeded the authorized budget.")
                    await self._notify(event)
                elif event.kind == ProviderEventKind.ERROR:
                    raise RealtimeSessionError("Realtime provider reported a terminal error.")
                elif event.kind == ProviderEventKind.CLOSED:
                    raise RealtimeSessionError("Realtime provider closed the event stream.")
                else:
                    await self._notify(event)
            finally:
                event.wipe()
        if not self._closing:
            raise RealtimeSessionError("Realtime provider event stream ended unexpectedly.")

    async def _run_workers(self) -> None:
        workers = [
            asyncio.create_task(self._send_frames(), name="skyfall-m30-frame-sender"),
            asyncio.create_task(self._send_audio(), name="skyfall-m30-audio-sender"),
            asyncio.create_task(self._receive_events(), name="skyfall-m30-event-reader"),
        ]
        try:
            done, pending = await asyncio.wait(
                workers, return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                exception = task.exception()
                if exception is not None:
                    raise exception
            if not self._closing:
                raise RealtimeSessionError("Realtime worker stopped unexpectedly.")
        except asyncio.CancelledError:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise
        except Exception:
            state_value = getattr(getattr(self.task_controller, "state", None), "value", None)
            normal_interruption = state_value in {
                TaskState.PAUSED.value, TaskState.TAKEN_OVER.value,
                TaskState.CANCELLED.value, TaskState.COMPLETED.value,
                TaskState.OUTCOME_UNKNOWN.value, TaskState.FAILED.value,
            }
            self._failed = not normal_interruption
            self._failure_code = (
                f"task_controller_{state_value}"
                if normal_interruption else "provider_worker_failed"
            )
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await self.stop(
                reason=self._failure_code,
                preserve_failure=not normal_interruption,
            )


__all__ = ["RealtimeSession", "RealtimeSessionError"]
