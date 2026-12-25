"""M27 tests for SkyfallCentralHost, versioned IPC, and thin MCP gateway."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from mcp.server import MCPServer

from orchestrator.central_host import HostLifecycleState, SkyfallCentralHost
from orchestrator.host_ipc import (
    HostIPCError,
    IPC_PROTOCOL_VERSION,
    MAX_IPC_MESSAGE_BYTES,
    ReplayGuard,
    decode_frame,
    encode_frame,
    validate_ipc_request,
    windows_pipe_name,
)
from orchestrator.locking import InstanceAlreadyRunning
from orchestrator.mcp_gateway import (
    MCPGatewayError,
    SkyfallMCPGateway,
    build_official_mcp_server,
)


class _FakeDesktopHost:
    def __init__(self, session):
        self.session = session
        self.closed = False
        self.stop_entered = threading.Event()
        self.block_ordinary = threading.Event()
        self.service = _FakeMCPService(self)

    def close(self):
        self.closed = True


class _FakeMCPService:
    def __init__(self, host: _FakeDesktopHost):
        self._host = host

    def call_tool(self, name, arguments=None):
        if self._host.block_ordinary.is_set() and name == "skyfall_status":
            self._host.stop_entered.wait(timeout=2.0)
        if name == "skyfall_status":
            return {"host": "ready", "privacy_mode": "PRIVATE"}
        if name == "skyfall_observe":
            return {"observed": True, "element_count": 3, "raw_values_returned": False}
        if name == "skyfall_propose":
            return {"proposal_id": "prop-1", "risk_level": "L2_CONFIRM", "status": "awaiting_host_review"}
        if name == "skyfall_execute_authorized":
            return {"status": "denied", "executed": False, "verified": False}
        raise ValueError(f"Unexpected tool: {name}")


def _fake_session():
    return SimpleNamespace(
        database=object(),
        config=SimpleNamespace(privacy_mode="PRIVATE"),
        gpu_manager=None,
        close=lambda: None,
    )


def test_central_host_lifecycle_transitions(tmp_path):
    host = SkyfallCentralHost(
        _fake_session(),
        lock_path=str(tmp_path / "host.lock"),
        desktop_host_factory=_FakeDesktopHost,
    )
    assert host.state == HostLifecycleState.STOPPED
    host.start()
    assert host.state == HostLifecycleState.READY
    assert host.health()["host_state"] == "ready"
    host.mark_degraded("simulated_degrade")
    assert host.state == HostLifecycleState.DEGRADED
    host.stop()
    assert host.state == HostLifecycleState.STOPPED


def test_central_host_single_instance_enforcement(tmp_path):
    lock_file = str(tmp_path / "single.lock")
    host1 = SkyfallCentralHost(_fake_session(), lock_path=lock_file, desktop_host_factory=_FakeDesktopHost)
    host2 = SkyfallCentralHost(_fake_session(), lock_path=lock_file, desktop_host_factory=_FakeDesktopHost)
    host1.start()
    try:
        with pytest.raises(InstanceAlreadyRunning):
            host2.start()
        assert host2.state == HostLifecycleState.STOPPED
    finally:
        host1.stop()
    # After host1 stops cleanly, host2 can start.
    host2.start()
    host2.stop()


def test_ipc_framing_validation_and_replay_guard():
    msg = {
        "protocol_version": IPC_PROTOCOL_VERSION,
        "message_type": "request",
        "request_id": "req-1",
        "operation": "host_health",
        "payload": {},
    }
    raw = encode_frame(msg)
    decoded = decode_frame(raw)
    req = validate_ipc_request(decoded)
    assert req.request_id == "req-1"
    assert req.operation == "host_health"

    with pytest.raises(HostIPCError) as exc:
        decode_frame(b"\x00\x01")
    assert exc.value.code == "E_IPC_FRAME"

    with pytest.raises(HostIPCError) as exc:
        encode_frame({"blob": "x" * (MAX_IPC_MESSAGE_BYTES + 10)})
    assert exc.value.code == "E_IPC_SIZE"

    guard = ReplayGuard(max_entries=16)
    assert guard.accept("id-1") is True
    assert guard.accept("id-1") is False
    assert guard.accept("id-2") is True

    pipe = windows_pipe_name("S-1-5-21-12345")
    assert pipe == r"\\.\pipe\Skyfall.CentralHost.v1.S-1-5-21-12345"


def test_gateway_forwards_tools_and_rejects_unknown_or_replay(tmp_path):
    host = SkyfallCentralHost(
        _fake_session(),
        lock_path=str(tmp_path / "gw.lock"),
        desktop_host_factory=_FakeDesktopHost,
    )
    host.start()
    try:
        gateway = SkyfallMCPGateway(host.create_local_client())
        assert gateway.call_tool("skyfall_host_health")["host_state"] == "ready"
        assert gateway.call_tool("skyfall_status")["privacy_mode"] == "PRIVATE"
        assert gateway.call_tool("skyfall_observe")["raw_values_returned"] is False
        assert gateway.call_tool("skyfall_propose", {"objective": "Open Notepad"})["proposal_id"] == "prop-1"
        assert gateway.call_tool("skyfall_execute_authorized", {"proposal_id": "prop-1"})["executed"] is False

        with pytest.raises(MCPGatewayError, match="allowlist"):
            gateway.call_tool("shell_exec", {"cmd": "whoami"})

        client = host.create_local_client()
        assert client.call("host_health", request_id="dup-1").status == "ok"
        replay = client.call("host_health", request_id="dup-1")
        assert replay.status == "error"
        assert replay.error_code == "E_IPC_REPLAY"
    finally:
        host.stop()


def test_official_mcp_sdk_v2_server_registers_gateway_tools(tmp_path):
    host = SkyfallCentralHost(_fake_session(), desktop_host_factory=_FakeDesktopHost)
    host.start()
    try:
        server = build_official_mcp_server(SkyfallMCPGateway(host.create_local_client()))
        assert isinstance(server, MCPServer)
    finally:
        host.stop()


def test_high_priority_stop_bypasses_blocked_ordinary_request(tmp_path):
    stopped: list[str] = []
    host = SkyfallCentralHost(
        _fake_session(),
        lock_path=str(tmp_path / "stop.lock"),
        desktop_host_factory=_FakeDesktopHost,
        stop_handler=lambda reason: stopped.append(reason),
    )
    host.start()
    try:
        desktop = host.desktop_host
        assert isinstance(desktop, _FakeDesktopHost)
        desktop.block_ordinary.set()

        ordinary_result = []

        def run_ordinary():
            ordinary_result.append(host.create_local_client().call("skyfall_status"))

        t = threading.Thread(target=run_ordinary)
        t.start()
        # Give ordinary request a moment to acquire _request_lock
        threading.Event().wait(0.05)

        stop_resp = host.create_local_client().call("skyfall_stop", {"reason": "user_emergency_stop"})
        desktop.stop_entered.set()
        t.join(timeout=2.0)

        assert stop_resp.status == "ok"
        assert stop_resp.payload["stop_requested"] is True
        assert stopped == ["user_emergency_stop"]
        assert desktop.closed is True
        assert host.stop_requested is True
        assert len(ordinary_result) == 1
    finally:
        host.stop()
