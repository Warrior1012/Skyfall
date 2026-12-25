"""M30 realtime multimodal session core.

Provider transports and OS device capture live in separate adapter packages.
"""
from .contracts import (
    ProviderEvent, ProviderEventKind, ProviderMode, RealtimeAudioPacket,
    RealtimeFramePacket, RealtimeSessionConfig, RealtimeSessionState,
    RealtimeToolCall,
)
from .policy_bridge import RealtimePolicyBridge, ToolCallReview
from .session import RealtimeSession, RealtimeSessionError
from .m28_bridge import (
    M28FrameHandoffError, make_m28_change_callback,
    submit_scoped_frame_from_m28_callback,
)
from .context import (
    RealtimeContextError, RealtimeControlContext, RealtimeVisualHintContext,
    RealtimeContextSnapshot, RealtimeContextBuilder, RealtimeContextCache,
    build_scoped_som_snapshot,
)
from .operator import (
    RealtimeOperatorError, TypedApprovalResponse, RealtimeToolExecutionResult,
    CoordinatedRealtimePolicyBridge, build_realtime_proposal_factory,
    RealtimeActionCoordinator, RealtimeOperator,
    make_visible_stop_approval_handler, build_realtime_operator,
)
from .budget import (
    RealtimeBudgetError, RealtimeBudgetMonthSummary,
    RealtimeBudgetSessionSummary, SQLiteRealtimeBudgetGuard,
)
from .windows_host import WindowsRealtimeHostError, WindowsRealtimeHost

__all__ = [
    "ProviderEvent", "ProviderEventKind", "ProviderMode",
    "RealtimeAudioPacket", "RealtimeFramePacket", "RealtimeSessionConfig",
    "RealtimeSessionState", "RealtimeToolCall", "RealtimePolicyBridge",
    "ToolCallReview", "RealtimeSession", "RealtimeSessionError",
    "M28FrameHandoffError", "make_m28_change_callback",
    "submit_scoped_frame_from_m28_callback",
    "RealtimeContextError", "RealtimeControlContext",
    "RealtimeVisualHintContext", "RealtimeContextSnapshot",
    "RealtimeContextBuilder", "RealtimeContextCache",
    "build_scoped_som_snapshot",
    "RealtimeOperatorError", "TypedApprovalResponse",
    "RealtimeToolExecutionResult", "CoordinatedRealtimePolicyBridge",
    "build_realtime_proposal_factory", "RealtimeActionCoordinator",
    "RealtimeOperator", "make_visible_stop_approval_handler",
    "build_realtime_operator",
    "RealtimeBudgetError", "RealtimeBudgetMonthSummary",
    "RealtimeBudgetSessionSummary", "SQLiteRealtimeBudgetGuard",
    "WindowsRealtimeHostError", "WindowsRealtimeHost",
]
