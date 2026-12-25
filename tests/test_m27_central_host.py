"""M27 tests for SkyfallCentralHost, versioned IPC, and thin MCP gateway."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from mcp import Client, StdioServerParameters
from mcp.server import MCPServer
from mcp.client.streamable_http import streamable_http_client

from orchestrator.central_host import HostLifecycleState, SkyfallCentralHost
from orchestrator.action_contract import RiskLevel, TaskState
from orchestrator.mcp_host import _PendingDesktopTask, SkyfallMCPDesktopHost
from orchestrator.host_ipc import (
    HostIPCError,
    IPC_PROTOCOL_VERSION,
    IPCResponse,
    MAX_IPC_MESSAGE_BYTES,
    ReplayGuard,
    decode_frame,
    encode_frame,
    validate_ipc_request,
    windows_pipe_name,
)
from orchestrator.locking import InstanceAlreadyRunning, SingleInstanceLock
from orchestrator.windows_named_pipe import WindowsNamedPipeClient, WindowsNamedPipeServer
from orchestrator.windows_security import (
    WindowsSecurityError, current_user_sid, inspect_pipe_dacl_allowed_sids,
    validate_sid_text, verify_named_pipe_client,
)
from orchestrator.mcp_gateway import (
    MCPGatewayError,
    SkyfallMCPGateway,
    build_official_mcp_server,
    run_official_mcp_streamable_http,
)


class _FakeDesktopHost:
    def __init__(self, session):
        self.session = session
        self.closed = False
        self.stop_entered = threading.Event()
        self.ordinary_entered = threading.Event()
        self.block_ordinary = threading.Event()
        self.service = _FakeMCPService(self)

    def request_stop(self, _reason="stop"):
        self.stop_entered.set()
        self.closed = True

    def close(self):
        self.closed = True


class _FakeMCPService:
    def __init__(self, host: _FakeDesktopHost):
        self._host = host

    def call_tool(self, name, arguments=None):
        if self._host.block_ordinary.is_set() and name == "skyfall_status":
            self._host.ordinary_entered.set()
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


def test_new_proposal_does_not_clear_stop_before_inflight_request_observes_it():
    session = _fake_session()
    desktop = _FakeDesktopHost(session)
    host = SkyfallCentralHost(session, desktop_host_factory=lambda _session: desktop)
    host.start()
    entered = threading.Event()
    release = threading.Event()

    def blocked_status(_name, _arguments=None):
        entered.set()
        release.wait(timeout=5.0)
        return {"host": "ready", "privacy_mode": "PRIVATE"}

    desktop.service.call_tool = blocked_status
    normal_result = []
    proposal_result = []

    def normal_call():
        raw = encode_frame({
            "protocol_version": IPC_PROTOCOL_VERSION,
            "message_type": "request",
            "request_id": "blocked-before-stop",
            "operation": "skyfall_status",
            "payload": {},
        })
        normal_result.append(decode_frame(host.handle_ipc_frame(raw)))

    def proposal_call():
        raw = encode_frame({
            "protocol_version": IPC_PROTOCOL_VERSION,
            "message_type": "request",
            "request_id": "new-proposal-after-stop",
            "operation": "skyfall_propose",
            "payload": {"objective": "Open Notepad"},
        })
        proposal_result.append(decode_frame(host.handle_ipc_frame(raw)))

    normal = threading.Thread(target=normal_call, daemon=True)
    proposal = threading.Thread(target=proposal_call, daemon=True)
    normal.start()
    try:
        assert entered.wait(2.0)
        stop = host.handle_ipc_frame(encode_frame({
            "protocol_version": IPC_PROTOCOL_VERSION,
            "message_type": "request",
            "request_id": "priority-stop",
            "operation": "skyfall_stop",
            "payload": {"reason": "test_stop"},
        }))
        assert decode_frame(stop)["status"] == "ok"

        proposal.start()
        # Let the proposal reach and wait on the ordinary lock while the
        # blocked status request still owns it. Stop must remain set.
        time.sleep(0.05)
        assert host.stop_requested is True
        release.set()
        normal.join(2.0)
        proposal.join(2.0)
        assert normal_result[0]["status"] == "error"
        assert normal_result[0]["error_code"] == "E_HOST_STOPPED"
        assert proposal_result[0]["status"] == "ok"
        # A fresh proposal may reset task-level Stop after serializing.
        assert host.stop_requested is False
    finally:
        release.set()
        normal.join(2.0)
        proposal.join(2.0)
        host.stop()


def test_central_host_scans_recovery_before_exposing_desktop_host(tmp_path):
    events = []
    session = _fake_session()
    session.scan_recovery = lambda: events.append("recovery_scan") or {"reclassified_interrupted": 2}

    def make_desktop_host(current_session):
        assert current_session is session
        events.append("desktop_host")
        return _FakeDesktopHost(current_session)

    host = SkyfallCentralHost(
        session,
        lock_path=str(tmp_path / "recovery-host.lock"),
        desktop_host_factory=make_desktop_host,
    )
    host.start()
    try:
        assert events == ["recovery_scan", "desktop_host"]
        assert host.state == HostLifecycleState.READY
    finally:
        host.stop()


def test_windows_sid_validation_rejects_sddl_ace_injection():
    assert validate_sid_text("S-1-5-18") == "S-1-5-18"
    assert validate_sid_text("S-1-5-21-1000-2000-3000-4000") == "S-1-5-21-1000-2000-3000-4000"
    for malicious in (
        "S-1-5-18)(A;;GA;;;WD",
        "S-1-5-18);O:BA",
        "S-1-5-18;D:(A;;GA;;;WD)",
        "S-1-5-18\\n(A;;GA;;;WD)",
        "S-1-5",
        "S-1-5-18-" + "-".join("1" for _ in range(16)),
    ):
        with pytest.raises(WindowsSecurityError, match="canonical Windows SID"):
            validate_sid_text(malicious)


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


def test_ipc_encoder_rejects_raw_credentials_inside_innocuous_fields():
    secret = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    with pytest.raises(HostIPCError, match="credential-like material"):
        encode_frame({
            "protocol_version": IPC_PROTOCOL_VERSION,
            "message_type": "request",
            "request_id": "safe-request-id",
            "operation": "skyfall_propose",
            "payload": {"objective": "Please use this " + secret},
        })


def test_ipc_decoder_rejects_raw_credentials_in_untrusted_frames():
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"
    message = {
        "protocol_version": IPC_PROTOCOL_VERSION,
        "message_type": "response",
        "request_id": "safe-request-id",
        "status": "ok",
        "payload": {"message": secret},
    }
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    frame = len(body).to_bytes(4, "big") + body

    with pytest.raises(HostIPCError, match="credential-like material"):
        decode_frame(frame)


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



def _ipc_response(raw: bytes, *, replay_guard=None):
    from orchestrator.host_ipc import validate_ipc_request
    request = validate_ipc_request(decode_frame(raw))
    if replay_guard is not None and not replay_guard.accept(request.request_id):
        response = IPCResponse(
            IPC_PROTOCOL_VERSION, "response", request.request_id, "error", {},
            "E_IPC_REPLAY", "Duplicate request rejected.",
        )
    else:
        response = IPCResponse(
            IPC_PROTOCOL_VERSION, "response", request.request_id, "ok",
            {"operation": request.operation, "payload_size": len(json.dumps(request.payload))},
        )
    return encode_frame(response.to_dict())


def _unique_test_pipe() -> str:
    sid = current_user_sid()
    return windows_pipe_name(sid, version="m27t" + uuid4().hex[:8])


def test_central_host_session_factory_runs_after_lock_and_closes_session():
    made = []
    closed = []
    session = _fake_session()
    session.close = lambda: closed.append(True)

    def factory():
        made.append(True)
        return session

    host = SkyfallCentralHost(session_factory=factory, desktop_host_factory=_FakeDesktopHost)
    assert made == []
    host.start()
    assert made == [True]
    assert host.session is session
    host.stop()
    assert closed == [True]




def test_streamable_http_gateway_rejects_weak_or_non_hex_bearer_tokens():
    gateway = SkyfallMCPGateway(SimpleNamespace(call=lambda *_args, **_kwargs: None))
    for token in ("", "A" * 63, "G" * 64, "a" * 32 + " " + "b" * 32):
        with pytest.raises(MCPGatewayError, match="256 bits"):
            run_official_mcp_streamable_http(gateway, port=8765, token=token)

def test_ipc_rejects_unsupported_versions_and_unknown_operations():
    base = {
        "protocol_version": "99.0",
        "message_type": "request",
        "request_id": "future-version",
        "operation": "host_health",
        "payload": {},
    }
    with pytest.raises(HostIPCError, match="Unsupported IPC protocol version"):
        validate_ipc_request(base)
    base["protocol_version"] = IPC_PROTOCOL_VERSION
    base["operation"] = "run_shell"
    with pytest.raises(HostIPCError, match="not in the allowlist"):
        validate_ipc_request(base)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes and token APIs")
def test_windows_named_pipe_cross_process_roundtrip_dacl_sid_and_impersonation_cleanup():
    authenticated_pids = []
    authentication_cleanup_errors = []
    sid = current_user_sid()

    def after_auth(pipe_handle, client_pid):
        authenticated_pids.append(client_pid)
        try:
            # Exercise the failure path on the real connected pipe. The verifier
            # must revert impersonation even when the expected SID is wrong.
            with pytest.raises(WindowsSecurityError, match="token SID"):
                verify_named_pipe_client(pipe_handle, "S-1-5-18")
            import ctypes
            from ctypes import wintypes
            advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentThread.argtypes = ()
            kernel32.GetCurrentThread.restype = wintypes.HANDLE
            token = wintypes.HANDLE()
            advapi32.OpenThreadToken.argtypes = (
                wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.POINTER(wintypes.HANDLE),
            )
            advapi32.OpenThreadToken.restype = wintypes.BOOL
            ctypes.set_last_error(0)
            assert not advapi32.OpenThreadToken(
                kernel32.GetCurrentThread(), 0x0008, True, ctypes.byref(token),
            ), "server worker thread must not remain impersonated after verification failure"
            assert ctypes.get_last_error() == 1008  # ERROR_NO_TOKEN
        except BaseException as exc:
            authentication_cleanup_errors.append(exc)

    pipe_replay_guard = ReplayGuard(max_entries=64)
    server = WindowsNamedPipeServer(
        lambda raw: _ipc_response(raw, replay_guard=pipe_replay_guard),
        pipe_name=_unique_test_pipe(),
        expected_user_sid=sid,
        request_timeout_seconds=5.0,
        on_authenticated_client=after_auth,
    )
    server.start()
    try:
        dacl_sids = server.observed_dacl_sids
        assert sid in dacl_sids
        assert "S-1-5-18" in dacl_sids
        assert "S-1-1-0" not in dacl_sids
        assert "S-1-5-11" not in dacl_sids

        # The gateway client runs in a different OS process. A 40 KiB payload
        # is written in multiple chunks and reassembled by the server.
        script = (
            "import json, os, sys; "
            "from orchestrator.windows_named_pipe import WindowsNamedPipeClient; "
            "c=WindowsNamedPipeClient(pipe_name=sys.argv[1], timeout_seconds=10); "
            "r=c.call('host_health', {'blob':'x'*40000}); "
            "print(json.dumps({'status':r.status,'payload':r.payload,'pid':os.getpid()}), flush=True)"
        )
        root = str(Path(__file__).resolve().parents[1])
        child = subprocess.run(
            [sys.executable, "-c", script, server.pipe_name],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert child.returncode == 0, child.stderr
        result = json.loads(child.stdout.strip())
        assert result["status"] == "ok"
        assert result["payload"]["payload_size"] > 40000
        assert authenticated_pids == [result["pid"]]
        assert not authentication_cleanup_errors, authentication_cleanup_errors

        # Replay protection is enforced by the server authority across newly
        # opened per-request pipe connections.
        client = WindowsNamedPipeClient(pipe_name=server.pipe_name, timeout_seconds=5.0)
        first = client.call("host_health", request_id="pipe-replay-1")
        replay = client.call("host_health", request_id="pipe-replay-1")
        assert first.status == "ok"
        assert replay.status == "error"
        assert replay.error_code == "E_IPC_REPLAY"
    finally:
        server.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes and token APIs")
def test_windows_named_pipe_rejects_another_sid_at_the_os_dacl():
    # A SYSTEM-only ACL is used deliberately. The current interactive user
    # can see the pipe name but must be denied by the OS at CreateFileW.
    pipe = _unique_test_pipe()
    server = WindowsNamedPipeServer(
        _ipc_response,
        pipe_name=pipe,
        expected_user_sid="S-1-5-18",
        request_timeout_seconds=1.0,
    )
    server.start()
    try:
        assert set(server.observed_dacl_sids) == {"S-1-5-18"}
        client = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=0.5)
        with pytest.raises(HostIPCError) as error:
            client.call("host_health")
        assert error.value.code == "E_IPC_DENIED"
    finally:
        server.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="requires the Windows kernel mutex")
def test_windows_per_user_mutex_contention_and_abandoned_owner_recovery():
    first = SingleInstanceLock()
    second = SingleInstanceLock()
    first.acquire()
    try:
        with pytest.raises(InstanceAlreadyRunning):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()

    # Keep a non-owning kernel handle open in the parent. Otherwise the
    # named mutex object may be destroyed after the child exits, before the
    # parent can observe WAIT_ABANDONED on a newly created object.
    import ctypes
    from ctypes import wintypes
    from orchestrator.windows_security import (
        build_restricted_security_attributes, free_security_descriptor,
    )
    mutex_observer = SingleInstanceLock()
    sid = current_user_sid()
    attributes, descriptor, _sddl = build_restricted_security_attributes(sid)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    try:
        observed_handle = kernel32.CreateMutexW(
            ctypes.byref(attributes), False, mutex_observer.mutex_name,
        )
    finally:
        free_security_descriptor(descriptor)
    assert observed_handle

    # The child exits without ReleaseMutex. Windows must report WAIT_ABANDONED
    # to the parent waiting on the same still-live kernel mutex object.
    script = (
        "import os; from orchestrator.locking import SingleInstanceLock; "
        "lock=SingleInstanceLock(); lock.acquire(); print('held', flush=True); os._exit(0)"
    )
    try:
        child = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
        assert child.returncode == 0
        assert child.stdout.strip() == "held"
        recovered = SingleInstanceLock()
        recovered.acquire()
        try:
            assert recovered.abandoned is True
        finally:
            recovered.release()
    finally:
        kernel32.CloseHandle(observed_handle)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes and token APIs")
def test_windows_pipe_reconnects_after_server_restart_and_reports_unavailable():
    pipe = _unique_test_pipe()
    client = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=0.5)
    server = WindowsNamedPipeServer(_ipc_response, pipe_name=pipe)
    server.start()
    try:
        assert client.call("host_health").status == "ok"
    finally:
        server.stop()
    with pytest.raises(HostIPCError) as unavailable:
        client.call("host_health")
    assert unavailable.value.code == "E_HOST_UNAVAILABLE"

    restarted = WindowsNamedPipeServer(_ipc_response, pipe_name=pipe)
    restarted.start()
    try:
        assert client.call("host_health").status == "ok"
    finally:
        restarted.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes and token APIs")
def test_windows_priority_pipe_stop_does_not_queue_behind_blocked_normal_requests():
    host = SkyfallCentralHost(
        _fake_session(),
        desktop_host_factory=_FakeDesktopHost,
    )
    host.start()
    desktop = host.desktop_host
    desktop.block_ordinary.set()
    pipe = _unique_test_pipe()
    server = WindowsNamedPipeServer(
        host.handle_ipc_frame, pipe_name=pipe, request_timeout_seconds=8.0,
    )
    server.start()
    normal = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=7.0)
    priority = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=1.5)
    result = []
    worker = threading.Thread(
        target=lambda: result.append(normal.call("skyfall_status")),
        daemon=True,
    )
    worker.start()
    try:
        assert desktop.ordinary_entered.wait(2.0)
        started = time.monotonic()
        stop_result = priority.call("skyfall_stop", {"reason": "emergency"})
        assert time.monotonic() - started < 1.0
        assert stop_result.status == "ok"
        assert stop_result.payload["stop_requested"] is True
        assert desktop.stop_entered.is_set()
        assert desktop.closed is True
    finally:
        worker.join(3.0)
        server.stop()
        host.stop()
    assert len(result) == 1
    assert result[0].status == "error"
    assert result[0].error_code == "E_HOST_STOPPED"


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes and token APIs")
def test_real_stdio_mcp_client_discovers_and_calls_tools_through_central_host():
    host = SkyfallCentralHost(_fake_session(), desktop_host_factory=_FakeDesktopHost)
    host.start()
    pipe = _unique_test_pipe()
    pipe_server = WindowsNamedPipeServer(host.handle_ipc_frame, pipe_name=pipe)
    pipe_server.start()
    root = str(Path(__file__).resolve().parents[1])

    async def exercise():
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "orchestrator.mcp_gateway", "--transport", "stdio", "--pipe-name", pipe],
            cwd=root,
            env={
                **{key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
                                      "LOCALAPPDATA", "APPDATA", "USERPROFILE", "PYTHONHOME"}},
                "PYTHONPATH": root,
            },
        )
        async with Client(parameters) as client:
            listing = await client.list_tools()
            names = {tool.name for tool in listing.tools}
            assert names == {
                "skyfall_host_health",
                "skyfall_status",
                "skyfall_observe",
                "skyfall_propose",
                "skyfall_execute_authorized",
                "skyfall_stop",
            }
            health = await client.call_tool("skyfall_host_health", {})
            assert health.structured_content["host_state"] == "ready"
            proposal = await client.call_tool("skyfall_propose", {"objective": "Open Notepad"})
            assert proposal.structured_content["proposal_id"] == "prop-1"
            status = await client.call_tool("skyfall_status", {})
            assert status.structured_content["privacy_mode"] == "PRIVATE"

        # Start three additional official MCP stdio clients at once. Each
        # gets an independent Gateway subprocess and shares the one Host.
        async def concurrent_mcp_client():
            concurrent_parameters = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-m", "orchestrator.mcp_gateway", "--transport", "stdio",
                    "--pipe-name", pipe,
                ],
                cwd=root,
                env={
                    **{
                        key: value for key, value in os.environ.items()
                        if key.upper() in {
                            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
                            "LOCALAPPDATA", "APPDATA", "USERPROFILE", "PYTHONHOME",
                        }
                    },
                    "PYTHONPATH": root,
                },
            )
            async with Client(concurrent_parameters) as concurrent_client:
                concurrent_tools = await concurrent_client.list_tools()
                assert "skyfall_status" in {tool.name for tool in concurrent_tools.tools}
                concurrent_status = await concurrent_client.call_tool("skyfall_status", {})
                assert concurrent_status.structured_content["privacy_mode"] == "PRIVATE"

        await asyncio.gather(*(concurrent_mcp_client() for _ in range(3)))

        # Additional native IPC clients share the same Central Host. Request
        # IDs are replay-checked across fresh Named Pipe connections.
        native_client = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=5.0)
        first = native_client.call("host_health", request_id="mcp-pipe-replay")
        replay = native_client.call("host_health", request_id="mcp-pipe-replay")
        assert first.status == "ok"
        assert replay.status == "error"
        assert replay.error_code == "E_IPC_REPLAY"

        concurrent_results = []
        client_threads = [
            threading.Thread(
                target=lambda: concurrent_results.append(
                    native_client.call("skyfall_status").status
                ),
                daemon=True,
            )
            for _ in range(4)
        ]
        for thread in client_threads:
            thread.start()
        for thread in client_threads:
            thread.join(5.0)
        assert concurrent_results == ["ok"] * 4

    try:
        asyncio.run(exercise())
    finally:
        pipe_server.stop()
        host.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Named Pipe and loopback HTTP transport")
def test_streamable_http_mcp_requires_auth_and_valid_host_origin_and_uses_real_client():
    host = SkyfallCentralHost(_fake_session(), desktop_host_factory=_FakeDesktopHost)
    host.start()
    pipe = _unique_test_pipe()
    pipe_server = WindowsNamedPipeServer(host.handle_ipc_frame, pipe_name=pipe)
    pipe_server.start()
    token = uuid4().hex + uuid4().hex
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    root = str(Path(__file__).resolve().parents[1])
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
                           "LOCALAPPDATA", "APPDATA", "USERPROFILE", "PYTHONHOME"}
    }
    env["PYTHONPATH"] = root
    env["SKYFALL_MCP_HTTP_TOKEN"] = token
    process = subprocess.Popen(
        [
            sys.executable, "-m", "orchestrator.mcp_gateway",
            "--transport", "streamable-http", "--port", str(port), "--pipe-name", pipe,
        ],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    endpoint = f"http://127.0.0.1:{port}/mcp"

    async def exercise():
        import httpx2
        from mcp import Client
        from mcp.client.streamable_http import streamable_http_client

        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx2.Timeout(5.0, read=10.0),
        ) as http:
            transport = streamable_http_client(endpoint, http_client=http)
            async with Client(transport) as client:
                listing = await client.list_tools()
                assert "skyfall_status" in {tool.name for tool in listing.tools}
                status = await client.call_tool("skyfall_status", {})
                assert status.structured_content["privacy_mode"] == "PRIVATE"

    try:
        # Verify unauthenticated and hostile Host/Origin requests are rejected
        # before running the actual official SDK client.
        import urllib.error
        import urllib.request

        ready = False
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if process.poll() is not None:
                stderr = process.stderr.read() if process.stderr else ""
                pytest.fail(f"Streamable HTTP gateway exited early: {stderr}")
            try:
                req = urllib.request.Request(endpoint, method="GET")
                urllib.request.urlopen(req, timeout=0.5)
            except urllib.error.HTTPError as error:
                if error.code == 401:
                    ready = True
                    break
            except (OSError, TimeoutError):
                pass
            time.sleep(0.1)
        assert ready, "HTTP gateway did not become ready or did not require a bearer token."

        hostile_host = urllib.request.Request(endpoint, headers={
            "Authorization": f"Bearer {token}",
            "Host": f"evil.example:{port}",
        }, method="GET")
        with pytest.raises(urllib.error.HTTPError) as bad_host:
            urllib.request.urlopen(hostile_host, timeout=2)
        assert bad_host.value.code == 421

        hostile_origin = urllib.request.Request(endpoint, headers={
            "Authorization": f"Bearer {token}",
            "Origin": "https://evil.example",
        }, method="GET")
        with pytest.raises(urllib.error.HTTPError) as bad_origin:
            urllib.request.urlopen(hostile_origin, timeout=2)
        assert bad_origin.value.code == 403

        asyncio.run(exercise())
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        if process.stderr:
            process.stderr.close()
        pipe_server.stop()
        host.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes")
def test_windows_pipe_listener_failure_is_reported_to_persistent_host_supervisor(monkeypatch):
    from orchestrator import windows_named_pipe as pipe_module

    pipe = _unique_test_pipe()
    original_create_pipe = pipe_module._create_pipe
    fail_next_listener_recreate = threading.Event()

    def create_pipe_or_fail(kernel32, pipe_name, user_sid):
        if fail_next_listener_recreate.is_set():
            raise HostIPCError("E_TEST_LISTENER_FAILURE", "simulated fatal listener failure")
        return original_create_pipe(kernel32, pipe_name, user_sid)

    monkeypatch.setattr(pipe_module, "_create_pipe", create_pipe_or_fail)
    server = WindowsNamedPipeServer(_ipc_response, pipe_name=pipe)
    server.start()
    client = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=3.0)
    try:
        assert server.running is True
        fail_next_listener_recreate.set()
        response = client.call("host_health")
        assert response.status == "ok"

        deadline = time.monotonic() + 2.0
        while server.failure is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert isinstance(server.failure, HostIPCError)
        assert server.failure.code == "E_TEST_LISTENER_FAILURE"
        assert server.running is False
    finally:
        server.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes")
def test_windows_pipe_server_times_out_incomplete_fragment_without_poisoning_listener():
    import ctypes
    import struct
    from ctypes import wintypes

    from orchestrator.windows_named_pipe import _kernel32

    pipe = _unique_test_pipe()
    count = []
    server = WindowsNamedPipeServer(
        lambda raw: (count.append(raw) or _ipc_response(raw)),
        pipe_name=pipe,
        request_timeout_seconds=0.25,
    )
    server.start()
    kernel32 = _kernel32()
    kernel32.WaitNamedPipeW(pipe, 1000)
    handle = kernel32.CreateFileW(pipe, 0xC0000000, 0, None, 3, 0x80, None)
    assert handle and int(getattr(handle, "value", handle)) != ctypes.c_void_p(-1).value
    try:
        mode = wintypes.DWORD(1)
        kernel32.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None)
        fragment = struct.pack(">I", 24)  # header says 24 bytes; no body follows
        buf = ctypes.create_string_buffer(fragment, len(fragment))
        written = wintypes.DWORD(0)
        assert kernel32.WriteFile(handle, buf, len(fragment), ctypes.byref(written), None)
        time.sleep(0.5)
    finally:
        kernel32.CloseHandle(handle)
    client = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=2)
    try:
        assert client.call("host_health").status == "ok"
        assert count
    finally:
        server.stop()



@pytest.mark.skipif(sys.platform != "win32", reason="requires persistent Windows Host process and Named Pipes")
def test_persistent_central_host_process_starts_serves_shutdowns_and_restarts(tmp_path):
    pipe = windows_pipe_name(current_user_sid(), version="m27p" + uuid4().hex[:8])
    root = str(Path(__file__).resolve().parents[1])
    env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
                           "USERPROFILE", "PYTHONHOME"}
    }
    # Isolate the process's database, workspace and configuration from the
    # CI runner profile; the Host does not need Ollama until a proposal is made.
    env["LOCALAPPDATA"] = str(tmp_path)
    env["PYTHONPATH"] = root

    def launch():
        return subprocess.Popen(
            [
                sys.executable, "-m", "orchestrator.central_host_process",
                "--pipe-name", pipe,
            ],
            cwd=root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )

    def wait_ready(process):
        client = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=1.0)
        deadline = time.monotonic() + 30.0
        last_error = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                stderr = process.stderr.read() if process.stderr else ""
                pytest.fail(f"Central Host exited before ready (code={process.returncode}): {stderr}")
            try:
                response = client.call("host_health")
                if response.status == "ok" and response.payload.get("host_state") == "ready":
                    return client
                last_error = response.error_code
            except HostIPCError as exc:
                last_error = exc.code
            time.sleep(0.1)
        pytest.fail(f"Persistent Central Host did not become ready: {last_error}")

    process = launch()
    restarted = None
    try:
        client = wait_ready(process)
        assert client.call("skyfall_status").status == "ok"
        shut = client.call("host_shutdown", {"reason": "integration_test"})
        assert shut.status == "ok"
        assert shut.payload["shutdown_requested"] is True
        process.wait(timeout=20.0)
        assert process.returncode == 0

        restarted = launch()
        restarted_client = wait_ready(restarted)
        assert restarted_client.call("host_health").payload["host_state"] == "ready"
        stopped = restarted_client.call("host_shutdown", {"reason": "integration_test_restart"})
        assert stopped.status == "ok"
        restarted.wait(timeout=20.0)
        assert restarted.returncode == 0
    finally:
        for child in (process, restarted):
            if child is not None and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5.0)
            if child is not None and child.stderr:
                child.stderr.close()





@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows Named Pipes")
def test_host_shutdown_is_high_priority_during_a_blocked_normal_request():
    host = SkyfallCentralHost(_fake_session(), desktop_host_factory=_FakeDesktopHost)
    host.start()
    desktop = host.desktop_host
    desktop.block_ordinary.set()
    pipe = _unique_test_pipe()
    server = WindowsNamedPipeServer(
        host.handle_ipc_frame, pipe_name=pipe, request_timeout_seconds=8.0,
    )
    server.start()
    ordinary = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=7.0)
    priority = WindowsNamedPipeClient(pipe_name=pipe, timeout_seconds=1.5)
    result = []
    worker = threading.Thread(
        target=lambda: result.append(ordinary.call("skyfall_status")),
        daemon=True,
    )
    worker.start()
    try:
        assert desktop.ordinary_entered.wait(2.0)
        started = time.monotonic()
        shutdown = priority.call("host_shutdown", {"reason": "integration_shutdown"})
        assert time.monotonic() - started < 1.0
        assert shutdown.status == "ok"
        assert shutdown.payload["shutdown_requested"] is True
        assert host.shutdown_requested is True
        assert desktop.stop_entered.is_set()
    finally:
        worker.join(3.0)
        server.stop()
        host.stop()
    assert len(result) == 1
    assert result[0].status == "error"
    assert result[0].error_code == "E_HOST_STOPPED"



@pytest.mark.parametrize(
    ("answer", "expected_status", "expected_dispatches"),
    [
        ("YES", "executed", 1),
        ("NO", "denied", 0),
    ],
)
def test_mcp_execute_requires_typed_human_receipt_even_for_l1(
    answer, expected_status, expected_dispatches,
):
    session = _fake_session()
    proposal_window = SimpleNamespace(handle=1001)
    proposal_window.matches = lambda other: other is fresh_observation.window
    fresh_observation = SimpleNamespace(
        window=SimpleNamespace(handle=1001),
        is_fresh=lambda: True,
    )
    proposal = SimpleNamespace(
        proposal_id="mcp-l1-human-approval",
        risk_level=RiskLevel.L1_AUTO,
        action_type="click_control",
        expires_at_utc=datetime.now(timezone.utc) + timedelta(seconds=60),
        window=proposal_window,
    )

    class Controller:
        def __init__(self):
            self.state = TaskState.AWAITING_APPROVAL
            self.completed = False
        def check(self):
            return None
        def observed(self, _observation):
            return None
        def complete(self, _reason):
            self.completed = True
            self.state = TaskState.COMPLETED
        def cancel(self, _reason):
            self.state = TaskState.CANCELLED

    class Approvals:
        def __init__(self):
            self.decisions = []
        def record_decision(self, proposal_id, *, approved, channel,
                            current_observation, reason):
            decision = SimpleNamespace(
                proposal_id=proposal_id,
                approved=approved,
                channel=channel,
                reason=reason,
            )
            self.decisions.append(decision)
            return decision

    class Dispatcher:
        def __init__(self):
            self.calls = []
        def dispatch(self, _proposal, *, approval, current_observation):
            self.calls.append((approval, current_observation))
            assert approval.approved is True
            assert approval.channel == "typed"
            return SimpleNamespace(
                status="executed", executed=True, verified=True, error_code=None,
            )

    class Runtime:
        def __init__(self):
            self.controller = Controller()
            self.approvals = Approvals()
            self.dispatcher = Dispatcher()
            self.cleaned = False
        def stop_windows_controls(self):
            self.cleaned = True
        def clear_secrets(self):
            self.cleaned = True

    class StopControl:
        def __init__(self):
            self.requested_words = []
            self.stopped = False
        def request_approval(self, _proposal, *, confirmation_word,
                             preview_text, timeout):
            self.requested_words.append(confirmation_word)
            assert preview_text is None
            assert timeout > 0
            return answer
        def stop(self):
            self.stopped = True

    runtime = Runtime()
    stop_control = StopControl()
    host = SkyfallMCPDesktopHost(
        session,
        runtime_builder=lambda *_args, **_kwargs: None,
        stop_control_factory=lambda *_args, **_kwargs: None,
        target_observer=lambda _runtime, _proposal: fresh_observation,
    )
    with host._lock:
        host._pending = _PendingDesktopTask(
            runtime, stop_control, fresh_observation, proposal, None,
        )

    result = host.execute_authorized(proposal.proposal_id)
    host.close()

    assert result["status"] == expected_status
    assert stop_control.requested_words == ["YES"]
    assert len(runtime.approvals.decisions) == 1
    assert runtime.approvals.decisions[0].channel == "typed"
    assert runtime.approvals.decisions[0].approved is (answer == "YES")
    assert len(runtime.dispatcher.calls) == expected_dispatches
    assert runtime.cleaned is True
    assert stop_control.stopped is True
