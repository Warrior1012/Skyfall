"""M33: supervised Windows host composition for the M30–M32 realtime stack.

This module wires existing V4 authorities and M28's exact-HWND capture loop.
It does not own screen capture, action policy, approvals, provider transport,
or device implementation. Provider/device objects are injected at the boundary.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import inspect
from typing import Any, Callable

from ..action_contract import ExecutionMode
from ..hybrid_runtime import HybridRuntime
from ..runtime_control import TaskController, UserInputMonitor
from ..secret_vault import SessionVault
from .contracts import (
    ProviderEvent, ProviderEventKind, RealtimeProvider, RealtimeSessionConfig,
    RealtimeSessionState,
)
from .operator import (
    RealtimeOperator, build_realtime_operator,
    build_realtime_proposal_factory, make_visible_stop_approval_handler,
)


class WindowsRealtimeHostError(RuntimeError):
    """Realtime Windows host could not preserve the shared V4 contracts."""


_TERMINAL_STATES = {
    RealtimeSessionState.STOPPED,
    RealtimeSessionState.FAILED,
}


class WindowsRealtimeHost:
    """Compose M30–M32 with one exact V4 runtime and injected Windows devices.

    result_sink is deliberately mandatory. The M30 provider protocol does not
    define tool-result continuation, and the current local Ollama adapter does
    not pretend to support it. A provider/host adapter must explicitly supply
    the bounded result transport before model tool calls can continue.

    Microphone capture starts only after RealtimeSession.start() has accepted
    typed session and microphone consent. Frames use M28's scoped capture and
    synchronous worker-thread handoff, so the M30 event loop never blocks on
    Future.result() and M28 never releases pixels before M30 copies them.
    """

    def __init__(
        self,
        *,
        runtime: HybridRuntime,
        config: RealtimeSessionConfig,
        provider: RealtimeProvider,
        observer: Callable | None = None,
        result_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        frame_target: str | None = None,
        visible_stop: Any = None,
        microphone: Any = None,
        playback: Any = None,
        speech_output: Any = None,
        approval_handler: Callable | None = None,
        live_frames_enabled: bool = True,
        budget_guard: Any = None,
        cloud_frame_authorizer: Callable | None = None,
        cloud_audio_authorizer: Callable | None = None,
        external_context_authorizer: Callable | None = None,
        visual_snapshot_provider: Callable | None = None,
        on_text: Callable[[str, str], Any] | None = None,
        on_event: Callable[[ProviderEvent], Any] | None = None,
    ):
        if not isinstance(runtime, HybridRuntime):
            raise WindowsRealtimeHostError("An existing V4 HybridRuntime is required.")
        if not isinstance(config, RealtimeSessionConfig):
            raise WindowsRealtimeHostError("A typed M30 RealtimeSessionConfig is required.")
        if not callable(getattr(provider, "connect", None)) or type(getattr(provider, "is_local", None)) is not bool:
            raise WindowsRealtimeHostError("An M30 RealtimeProvider is required.")
        resolved_observer = getattr(runtime, "observer", None)
        if observer is not None and observer is not resolved_observer:
            raise WindowsRealtimeHostError(
                "Realtime host cannot replace the exact privacy-gated observer retained by V4."
            )
        resolved_result_sink = result_sink
        if resolved_result_sink is None:
            resolved_result_sink = getattr(provider, "send_tool_result", None)
        if not callable(resolved_observer) or not callable(resolved_result_sink):
            raise WindowsRealtimeHostError(
                "V4 runtime observer and bounded provider send_tool_result sink are required."
            )
        if not isinstance(runtime.controller, TaskController):
            raise WindowsRealtimeHostError("Runtime must expose the existing V4 TaskController.")
        if runtime.dispatcher.controller is not runtime.controller:
            raise WindowsRealtimeHostError("Hybrid dispatcher must share the exact V4 TaskController.")
        if runtime.dispatcher.approval_manager is not runtime.approvals:
            raise WindowsRealtimeHostError("Hybrid dispatcher must share the exact ApprovalReviewManager.")
        if runtime.dispatcher.policy_gate is not runtime.approvals.policy_gate:
            raise WindowsRealtimeHostError("Dispatcher and approvals must share the exact V4 PolicyGate.")
        if not callable(getattr(runtime.approvals.policy_gate, "assess_hybrid_action", None)):
            raise WindowsRealtimeHostError("An active V4 PolicyGate is required; missing policy authority fails closed.")
        if (
            runtime.dispatcher.safety_gate is not runtime.safety_gate
            or runtime.approvals.safety_gate is not runtime.safety_gate
        ):
            raise WindowsRealtimeHostError("Capture, dispatcher and approvals must share the exact V4 SafetyGate.")
        if runtime.dispatcher.mode == ExecutionMode.LIVE:
            if not isinstance(runtime.input_monitor, UserInputMonitor):
                raise WindowsRealtimeHostError("LIVE realtime requires the V4 UserInputMonitor takeover authority.")
            if runtime.dispatcher.input_monitor is not runtime.input_monitor:
                raise WindowsRealtimeHostError("LIVE dispatcher must use the exact UserInputMonitor started by the host.")
        if not isinstance(runtime.secret_vault, SessionVault):
            raise WindowsRealtimeHostError("M21 SessionVault is required for safe realtime text entry.")
        _pid_text, hwnd_text = config.target_window_id.split(":", 1)
        required_frame_target = f"hwnd:{hwnd_text}"
        chosen_frame_target = required_frame_target if frame_target is None else frame_target
        if chosen_frame_target != required_frame_target:
            raise WindowsRealtimeHostError("M28 capture target must match the configured exact HWND.")
        if type(live_frames_enabled) is not bool:
            raise WindowsRealtimeHostError("live_frames_enabled must be boolean.")
        if approval_handler is not None and not callable(approval_handler):
            raise WindowsRealtimeHostError("approval_handler must be callable.")
        if visual_snapshot_provider is not None and not callable(visual_snapshot_provider):
            raise WindowsRealtimeHostError("visual_snapshot_provider must be callable.")
        if external_context_authorizer is not None and not callable(external_context_authorizer):
            raise WindowsRealtimeHostError("external_context_authorizer must be callable.")
        if on_text is not None and not callable(on_text):
            raise WindowsRealtimeHostError("on_text must be callable.")
        if on_event is not None and not callable(on_event):
            raise WindowsRealtimeHostError("on_event must be callable.")
        if config.audio_enabled and microphone is None:
            from .audio.capture import WindowsMicrophoneCapture
            microphone = WindowsMicrophoneCapture()
        if microphone is not None and (
            not callable(getattr(microphone, "start", None))
            or not callable(getattr(microphone, "forward_to_session", None))
            or not callable(getattr(microphone, "close", None))
        ):
            raise WindowsRealtimeHostError("Microphone adapter must expose start, forward_to_session and close.")
        if playback is not None and (
            not callable(getattr(playback, "start", None))
            or not callable(getattr(playback, "play_chunk", None))
            or not callable(getattr(playback, "close", None))
        ):
            raise WindowsRealtimeHostError("Speaker adapter must expose start, play_chunk and close.")
        if speech_output is not None and not callable(getattr(speech_output, "speak", None)):
            raise WindowsRealtimeHostError("Speech output must expose speak().")
        if live_frames_enabled and not callable(getattr(runtime.safety_gate, "authorize_action", None)):
            raise WindowsRealtimeHostError("Configured V4 SafetyGate is required for M28 capture.")

        self.runtime = runtime
        self.config = config
        self.provider = provider
        self.observer = resolved_observer
        self.result_sink = resolved_result_sink
        self.frame_target = chosen_frame_target
        self.visible_stop = visible_stop
        self.microphone = microphone
        self.playback = playback
        self.speech_output = speech_output
        self.live_frames_enabled = live_frames_enabled
        self.on_text = on_text
        self.on_event = on_event
        self._hooks_started = False
        self._visible_stop_started = False
        self._started = False
        self._stopping = False
        self._closed = asyncio.Event()
        self._frame_task: asyncio.Task | None = None
        self._audio_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._cleanup_lock = asyncio.Lock()
        self._proposal_factory = build_realtime_proposal_factory(
            objective=runtime.controller.objective,
            safety_gate=runtime.safety_gate,
            secret_vault=runtime.secret_vault,
        )
        mode = runtime.dispatcher.mode
        if mode == ExecutionMode.LIVE:
            if visible_stop is None or getattr(visible_stop, "controller", None) is not runtime.controller:
                raise WindowsRealtimeHostError("LIVE realtime requires the visible Stop control bound to the same TaskController.")
            if approval_handler is None:
                approval_handler = make_visible_stop_approval_handler(
                    visible_stop,
                    secret_preview_resolver=self._proposal_factory.preview_text,
                )
        elif mode != ExecutionMode.DRY_RUN:
            raise WindowsRealtimeHostError("Unsupported V4 dispatcher mode.")
        self._approval_handler = approval_handler
        self.operator: RealtimeOperator = build_realtime_operator(
            config=config,
            provider=provider,
            controller=runtime.controller,
            approvals=runtime.approvals,
            dispatcher=runtime.dispatcher,
            observer=resolved_observer,
            proposal_factory=self._proposal_factory,
            result_sink=self._deliver_tool_result,
            approval_handler=approval_handler,
            budget_guard=budget_guard,
            cloud_frame_authorizer=cloud_frame_authorizer,
            cloud_audio_authorizer=cloud_audio_authorizer,
            external_context_authorizer=external_context_authorizer,
            cloud_context_authorizer=external_context_authorizer,
            visual_snapshot_provider=visual_snapshot_provider,
            event_sink=self._handle_provider_event,
        )

    @property
    def state(self) -> RealtimeSessionState:
        return self.operator.state

    @property
    def started(self) -> bool:
        return self._started and not self._stopping

    async def _deliver_tool_result(self, payload: Mapping[str, Any]) -> None:
        """Forward only the M32 allowlisted status envelope to the injected provider sink."""
        if not isinstance(payload, Mapping):
            raise WindowsRealtimeHostError("M32 provider result must be a mapping.")
        allowed = {
            "call_id", "proposal_id", "status", "verified",
            "error_code", "duration_ms", "context",
        }
        required = {"call_id", "proposal_id", "status", "verified", "duration_ms"}
        if set(payload) - allowed or not required <= set(payload):
            raise WindowsRealtimeHostError("M32 provider result contains unsupported fields.")
        safe = {
            "call_id": payload["call_id"],
            "proposal_id": payload["proposal_id"],
            "status": payload["status"],
            "verified": payload["verified"],
            "error_code": payload.get("error_code"),
            "duration_ms": payload["duration_ms"],
        }
        if "context" in payload:
            context = payload["context"]
            if not isinstance(context, Mapping) or context.get("kind") != "skyfall_realtime_context_v1":
                raise WindowsRealtimeHostError("Provider result context is not a sanitized M31 packet.")
            safe["context"] = dict(context)
        result = self.result_sink(safe)
        if inspect.isawaitable(result):
            await result

    async def _handle_provider_event(self, event: ProviderEvent) -> None:
        if not isinstance(event, ProviderEvent):
            raise WindowsRealtimeHostError("M30 provider emitted an untyped event.")
        if event.kind == ProviderEventKind.AUDIO_RESPONSE:
            if self.playback is None:
                raise WindowsRealtimeHostError("Provider emitted audio but no local speaker adapter is configured.")
            if not getattr(self.playback, "active", False):
                await self.playback.start(
                    sample_rate=event.audio_sample_rate,
                    channels=event.audio_channels,
                )
            await self.playback.play_chunk(
                event.audio_chunk,
                sample_rate=event.audio_sample_rate,
                channels=event.audio_channels,
            )
        elif event.kind in {ProviderEventKind.TEXT_DELTA, ProviderEventKind.TRANSCRIPT}:
            if self.on_text is not None:
                result = self.on_text(event.kind.value, event.text)
                if inspect.isawaitable(result):
                    await result
            if self.speech_output is not None:
                self.speech_output.speak(event.text, interrupt=False)
        if self.on_event is not None:
            result = self.on_event(event)
            if inspect.isawaitable(result):
                await result

    async def _run_frame_loop(self) -> None:
        if not self.live_frames_enabled:
            return
        from ..voice_live import (
            LiveFrameConfig, LiveFrameLoop, make_scoped_frame_capture,
        )
        from .m28_bridge import make_m28_change_callback
        from .context import build_scoped_som_snapshot

        event_loop = asyncio.get_running_loop()
        capture = make_scoped_frame_capture(
            self.runtime.safety_gate,
            target=self.frame_target,
            stop_check=self.runtime.controller.check,
            ttl_seconds=5.0,
        )
        def build_same_frame_context(scoped):
            try:
                som = build_scoped_som_snapshot(scoped)
                return self.operator.coordinator.context_builder.build(
                    scoped.observation, som,
                )
            except Exception:
                # OCR/OpenCV are descriptive. Their failure must not trigger
                # another capture or suppress independent M22 UIA context.
                return self.operator.coordinator.context_builder.build(
                    scoped.observation,
                )

        callback = make_m28_change_callback(
            self.operator.session,
            event_loop,
            context_provider=build_same_frame_context,
            context_publisher=self.operator.coordinator.publish_context,
        )
        frame_config = LiveFrameConfig(
            max_frames=self.config.max_frames,
            max_duration_seconds=self.config.max_duration_seconds,
        )
        loop = LiveFrameLoop(
            capture=capture,
            on_change=callback,
            config=frame_config,
        )
        try:
            await asyncio.to_thread(
                loop.run,
                stop_check=self.runtime.controller.check,
                max_frames=self.config.max_frames,
            )
        except Exception:
            if not self._stopping:
                await self.stop(reason="frame_capture_failed")
            raise

    async def _run_audio(self) -> None:
        if self.microphone is None:
            return
        try:
            await self.microphone.forward_to_session(self.operator.session)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._stopping:
                await self.stop(reason="microphone_stream_failed")
            raise

    async def _watch_session(self) -> None:
        while not self._stopping and self.operator.state not in _TERMINAL_STATES:
            await asyncio.sleep(0.1)
        if not self._stopping:
            self._stopping = True
            await self._cleanup_host_resources()

    async def start(
        self, *, confirmation: str,
        audio_consent: str | None = None,
        cloud_consent: str | None = None,
    ) -> None:
        """Collect typed consent in the caller UI, then start provider and devices."""
        if self._started or self._stopping:
            raise WindowsRealtimeHostError("Realtime host instances are single-use.")
        if confirmation != "YES":
            raise WindowsRealtimeHostError("Typed YES from the host consent UI is required.")
        live = self.runtime.dispatcher.mode == ExecutionMode.LIVE
        try:
            if live:
                hooks = self.runtime.start_windows_controls()
                if hooks is not True:
                    raise WindowsRealtimeHostError("Native input takeover hooks did not become active.")
                self._hooks_started = True
                if self.visible_stop.start() is not True:
                    raise WindowsRealtimeHostError("Visible Stop control did not start.")
                self._visible_stop_started = True

            await self.operator.start(
                confirmation=confirmation,
                audio_consent=audio_consent,
                cloud_consent=cloud_consent,
            )
            self._started = True
            if self.config.audio_enabled:
                if self.microphone is None:
                    raise WindowsRealtimeHostError("Audio is enabled but no microphone adapter is available.")
                await self.microphone.start(confirmed=True)
                self._audio_task = asyncio.create_task(
                    self._run_audio(), name="skyfall-realtime-audio-capture",
                )
            if self.live_frames_enabled:
                self._frame_task = asyncio.create_task(
                    self._run_frame_loop(), name="skyfall-realtime-m28-frames",
                )
            self._watch_task = asyncio.create_task(
                self._watch_session(), name="skyfall-realtime-host-watch",
            )
        except Exception:
            self._stopping = True
            await self.operator.stop(reason="host_start_failed")
            await self._cleanup_host_resources()
            raise

    async def wait_closed(self) -> None:
        """Wait until provider Stop/failure and all host-owned resources are closed."""
        await self._closed.wait()

    async def _cleanup_host_resources(self) -> None:
        async with self._cleanup_lock:
            current = asyncio.current_task()
            tasks = [
                task for task in (self._frame_task, self._audio_task)
                if task is not None and task is not current
            ]
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._frame_task = self._audio_task = None
            if self.microphone is not None:
                try:
                    await self.microphone.close()
                except Exception:
                    pass
            if self.playback is not None:
                try:
                    await self.playback.close()
                except Exception:
                    pass
            if self.speech_output is not None:
                try:
                    result = self.speech_output.stop()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    pass
            if self._visible_stop_started and self.visible_stop is not None:
                try:
                    self.visible_stop.stop()
                except Exception:
                    pass
                self._visible_stop_started = False
            if self._hooks_started:
                try:
                    self.runtime.stop_windows_controls()
                except Exception:
                    pass
                self._hooks_started = False
            else:
                self.runtime.clear_secrets()
            self._closed.set()

    async def stop(self, *, reason: str = "user_stop") -> None:
        if self._stopping:
            await self._closed.wait()
            return
        self._stopping = True
        try:
            await self.operator.stop(reason=reason)
        finally:
            await self._cleanup_host_resources()
            if self._watch_task is not None and self._watch_task is not asyncio.current_task() and not self._watch_task.done():
                self._watch_task.cancel()
                await asyncio.gather(self._watch_task, return_exceptions=True)


__all__ = ["WindowsRealtimeHostError", "WindowsRealtimeHost"]
