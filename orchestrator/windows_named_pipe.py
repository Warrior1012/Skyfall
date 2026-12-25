"""Real Windows Named Pipe transport for the M27 Central Host.

The transport uses native Win32 Named Pipes, restrictive SDDL ACLs, remote-client
rejection, token impersonation and a per-request 64 KiB framed JSON exchange.
The client opens a fresh connection per request, so a later call reconnects
cleanly after the Central Host process restarts.
"""
from __future__ import annotations

import ctypes
import struct
import sys
import threading
import time
from ctypes import wintypes
from typing import Callable

from .host_ipc import (
    HIGH_PRIORITY_OPERATIONS,
    HostIPCError,
    IPCRequest,
    IPCResponse,
    IPC_PROTOCOL_VERSION,
    MAX_IPC_MESSAGE_BYTES,
    _HEADER_STRUCT,
    encode_frame,
    decode_frame,
    windows_pipe_name,
)
from .windows_security import (
    WindowsSecurityError,
    build_restricted_security_attributes,
    current_user_sid,
    free_security_descriptor,
    inspect_pipe_dacl_allowed_sids,
    verify_named_pipe_client,
)

_PIPE_ACCESS_DUPLEX = 0x00000003
_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
_PIPE_TYPE_BYTE = 0x00000000
_PIPE_READMODE_BYTE = 0x00000000
_PIPE_NOWAIT = 0x00000001
_PIPE_UNLIMITED_INSTANCES = 255
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_ERROR_PIPE_CONNECTED = 535
_ERROR_PIPE_LISTENING = 536
_ERROR_NO_DATA = 232
_ERROR_BROKEN_PIPE = 109
_ERROR_PIPE_NOT_CONNECTED = 233
_ERROR_PIPE_BUSY = 231
_ERROR_FILE_NOT_FOUND = 2
_ERROR_SEM_TIMEOUT = 121
_ERROR_ACCESS_DENIED = 5
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def _require_windows() -> None:
    if sys.platform != "win32":
        raise HostIPCError("E_IPC_PLATFORM", "Native Windows Named Pipes require Windows.")


def _kernel32():
    _require_windows()
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreateNamedPipeW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    )
    dll.CreateNamedPipeW.restype = wintypes.HANDLE
    dll.ConnectNamedPipe.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
    dll.ConnectNamedPipe.restype = wintypes.BOOL
    dll.DisconnectNamedPipe.argtypes = (wintypes.HANDLE,)
    dll.DisconnectNamedPipe.restype = wintypes.BOOL
    dll.CloseHandle.argtypes = (wintypes.HANDLE,)
    dll.CloseHandle.restype = wintypes.BOOL
    dll.SetNamedPipeHandleState.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    )
    dll.SetNamedPipeHandleState.restype = wintypes.BOOL
    dll.WaitNamedPipeW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
    dll.WaitNamedPipeW.restype = wintypes.BOOL
    dll.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    dll.CreateFileW.restype = wintypes.HANDLE
    dll.PeekNamedPipe.argtypes = (
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    )
    dll.PeekNamedPipe.restype = wintypes.BOOL
    dll.ReadFile.argtypes = (
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    )
    dll.ReadFile.restype = wintypes.BOOL
    dll.WriteFile.argtypes = (
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    )
    dll.WriteFile.restype = wintypes.BOOL
    dll.FlushFileBuffers.argtypes = (wintypes.HANDLE,)
    dll.FlushFileBuffers.restype = wintypes.BOOL
    dll.GetCurrentThreadId.argtypes = ()
    dll.GetCurrentThreadId.restype = wintypes.DWORD
    dll.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    dll.OpenThread.restype = wintypes.HANDLE
    dll.CancelSynchronousIo.argtypes = (wintypes.HANDLE,)
    dll.CancelSynchronousIo.restype = wintypes.BOOL
    return dll


def _hval(handle) -> int:
    return int(getattr(handle, "value", handle) or 0)


def _create_pipe(kernel32, pipe_name: str, user_sid: str):
    attributes, descriptor, _sddl = build_restricted_security_attributes(user_sid)
    try:
        handle = kernel32.CreateNamedPipeW(
            pipe_name,
            _PIPE_ACCESS_DUPLEX,
            _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_NOWAIT | _PIPE_REJECT_REMOTE_CLIENTS,
            _PIPE_UNLIMITED_INSTANCES,
            MAX_IPC_MESSAGE_BYTES + _HEADER_STRUCT.size,
            MAX_IPC_MESSAGE_BYTES + _HEADER_STRUCT.size,
            0,
            ctypes.byref(attributes),
        )
    finally:
        free_security_descriptor(descriptor)
    if not handle or _hval(handle) == _INVALID_HANDLE_VALUE:
        error = ctypes.get_last_error()
        raise HostIPCError("E_IPC_PIPE_CREATE", f"Windows could not create the secure Named Pipe (winerror={error}).")
    return handle


def _connect_nonblocking(kernel32, handle, stop_event: threading.Event) -> bool:
    while not stop_event.is_set():
        ctypes.set_last_error(0)
        connected = kernel32.ConnectNamedPipe(handle, None)
        if connected:
            return True
        error = ctypes.get_last_error()
        if error == _ERROR_PIPE_CONNECTED:
            return True
        if error == _ERROR_PIPE_LISTENING:
            stop_event.wait(0.01)
            continue
        if error in (_ERROR_NO_DATA, _ERROR_PIPE_NOT_CONNECTED):
            stop_event.wait(0.01)
            continue
        if stop_event.is_set():
            return False
        raise HostIPCError("E_IPC_PIPE_CONNECT", f"Named Pipe connection failed (winerror={error}).")
    return False


def _peek_available(kernel32, handle) -> int:
    available = wintypes.DWORD(0)
    if not kernel32.PeekNamedPipe(
        handle, None, 0, None, ctypes.byref(available), None,
    ):
        error = ctypes.get_last_error()
        # With PIPE_NOWAIT, ERROR_NO_DATA means the connected peer has
        # not supplied bytes yet. It is not a disconnect; keep polling until
        # the frame deadline. Broken/not-connected errors are terminal.
        if error == _ERROR_NO_DATA:
            return 0
        if error in (_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED):
            return -1
        raise HostIPCError("E_IPC_PIPE_READ", f"Named Pipe inspection failed (winerror={error}).")
    return int(available.value)


def _read_exact(kernel32, handle, size: int, deadline: float) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        if time.monotonic() >= deadline:
            raise HostIPCError("E_IPC_TIMEOUT", "Timed out while reading a Named Pipe frame.")
        available = _peek_available(kernel32, handle)
        if available < 0:
            raise HostIPCError("E_IPC_DISCONNECTED", "Named Pipe client disconnected during a frame.")
        if available == 0:
            time.sleep(0.003)
            continue
        amount = min(available, size - len(chunks), 16 * 1024)
        buffer = ctypes.create_string_buffer(amount)
        read = wintypes.DWORD(0)
        if not kernel32.ReadFile(handle, buffer, amount, ctypes.byref(read), None):
            error = ctypes.get_last_error()
            if error in (_ERROR_NO_DATA, _ERROR_PIPE_NOT_CONNECTED):
                continue
            if error == _ERROR_BROKEN_PIPE:
                raise HostIPCError("E_IPC_DISCONNECTED", "Named Pipe client disconnected during a frame.")
            raise HostIPCError("E_IPC_PIPE_READ", f"Named Pipe read failed (winerror={error}).")
        if read.value <= 0:
            time.sleep(0.003)
            continue
        chunks.extend(buffer.raw[:read.value])
    return bytes(chunks)


def _write_all(kernel32, handle, data: bytes, deadline: float) -> None:
    offset = 0
    while offset < len(data):
        if time.monotonic() >= deadline:
            raise HostIPCError("E_IPC_TIMEOUT", "Timed out while writing a Named Pipe response.")
        amount = min(len(data) - offset, 16 * 1024)
        buffer = ctypes.create_string_buffer(data[offset:offset + amount], amount)
        written = wintypes.DWORD(0)
        if not kernel32.WriteFile(handle, buffer, amount, ctypes.byref(written), None):
            error = ctypes.get_last_error()
            if error in (_ERROR_NO_DATA, _ERROR_PIPE_BUSY):
                time.sleep(0.003)
                continue
            if error in (_ERROR_BROKEN_PIPE, _ERROR_PIPE_NOT_CONNECTED):
                raise HostIPCError("E_IPC_DISCONNECTED", "Named Pipe client disconnected before the response.")
            raise HostIPCError("E_IPC_PIPE_WRITE", f"Named Pipe write failed (winerror={error}).")
        if written.value <= 0:
            time.sleep(0.003)
            continue
        offset += int(written.value)


def _read_one_frame(kernel32, handle, deadline: float) -> bytes:
    header = _read_exact(kernel32, handle, _HEADER_STRUCT.size, deadline)
    (length,) = _HEADER_STRUCT.unpack(header)
    if length <= 0 or length > MAX_IPC_MESSAGE_BYTES:
        # Pass the invalid header to the existing strict protocol decoder so
        # its canonical E_IPC_SIZE response is preserved.
        return header
    return header + _read_exact(kernel32, handle, length, deadline)


def _validate_response(raw: bytes, request_id: str) -> IPCResponse:
    data = decode_frame(raw)
    if data.get("request_id") != request_id:
        raise HostIPCError("E_IPC_CORRELATION", "IPC response request_id mismatch.")
    if data.get("protocol_version") != IPC_PROTOCOL_VERSION:
        raise HostIPCError("E_IPC_VERSION", "Unsupported IPC response version.")
    if data.get("message_type") != "response" or data.get("status") not in {"ok", "error"}:
        raise HostIPCError("E_IPC_SCHEMA", "IPC response has an invalid message type or status.")
    payload = data.get("payload")
    if not isinstance(payload, dict):
        raise HostIPCError("E_IPC_SCHEMA", "IPC response payload must be an object.")
    return IPCResponse(
        protocol_version=IPC_PROTOCOL_VERSION,
        message_type="response",
        request_id=request_id,
        status=data["status"],
        payload=dict(payload),
        error_code=data.get("error_code"),
        error_message=data.get("error_message"),
    )


class WindowsNamedPipeServer:
    """Concurrent native Named Pipe listener with separate priority Stop channel."""

    def __init__(
        self,
        dispatch_frame: Callable[[bytes], bytes],
        *,
        pipe_name: str | None = None,
        expected_user_sid: str | None = None,
        request_timeout_seconds: float = 30.0,
        max_connections: int = 24,
        on_authenticated_client: Callable[[object, int], None] | None = None,
    ):
        _require_windows()
        if not callable(dispatch_frame):
            raise HostIPCError("E_IPC_CONFIG", "dispatch_frame must be callable.")
        if type(max_connections) is not int or not 2 <= max_connections <= 128:
            raise HostIPCError("E_IPC_CONFIG", "max_connections must be between 2 and 128.")
        if (
            isinstance(request_timeout_seconds, bool)
            or not isinstance(request_timeout_seconds, (int, float))
            or request_timeout_seconds <= 0
        ):
            raise HostIPCError("E_IPC_CONFIG", "request_timeout_seconds must be a positive number.")
        self.expected_user_sid = expected_user_sid or current_user_sid()
        self.pipe_name = pipe_name or windows_pipe_name(self.expected_user_sid)
        self.priority_pipe_name = self.pipe_name + ".priority"
        if on_authenticated_client is not None and not callable(on_authenticated_client):
            raise HostIPCError("E_IPC_CONFIG", "on_authenticated_client must be callable.")
        self.dispatch_frame = dispatch_frame
        # Optional diagnostics run only after native token/SID verification.
        # They are never consulted to grant or deny a client.
        self.on_authenticated_client = on_authenticated_client
        self.request_timeout_seconds = float(request_timeout_seconds)
        self.max_connections = max_connections
        self._stop_event = threading.Event()
        self._ready = threading.Event()
        self._state_lock = threading.RLock()
        self._listener_threads: list[threading.Thread] = []
        self._worker_threads: set[threading.Thread] = set()
        self._worker_handles: set[int] = set()
        self._active_normal = 0
        self._active_priority = 0
        self._ready_count = 0
        self._startup_error: BaseException | None = None
        self._observed_dacl_sids: tuple[str, ...] = ()

    @property
    def observed_dacl_sids(self) -> tuple[str, ...]:
        """Actual DACL SID entries queried from the OS pipe object."""
        with self._state_lock:
            return self._observed_dacl_sids

    @property
    def failure(self) -> BaseException | None:
        """Return a fatal listener failure so the persistent Host can fail closed."""
        with self._state_lock:
            return self._startup_error

    @property
    def running(self) -> bool:
        """True while at least one listener is alive and no fatal error was observed."""
        with self._state_lock:
            return (
                self._startup_error is None
                and any(thread.is_alive() for thread in self._listener_threads)
                and not self._stop_event.is_set()
            )

    def start(self, *, timeout_seconds: float = 5.0) -> None:
        if self._listener_threads and any(thread.is_alive() for thread in self._listener_threads):
            return
        with self._state_lock:
            if any(thread.is_alive() for thread in self._worker_threads):
                raise HostIPCError("E_IPC_PIPE_STATE", "Cannot restart Named Pipe listeners while old workers remain active.")
            self._listener_threads.clear()
            self._worker_threads.clear()
            self._worker_handles.clear()
            self._ready.clear()
            self._ready_count = 0
            self._startup_error = None
            self._observed_dacl_sids = ()
        self._stop_event.clear()
        for name, priority in ((self.pipe_name, False), (self.priority_pipe_name, True)):
            thread = threading.Thread(
                target=self._listen, args=(name, priority),
                name="SkyfallPipePriority" if priority else "SkyfallPipeListener",
                daemon=True,
            )
            self._listener_threads.append(thread)
            thread.start()
        if not self._ready.wait(timeout_seconds):
            self.stop()
            raise HostIPCError("E_IPC_PIPE_START", "Named Pipe listeners did not become ready.")
        if self._startup_error is not None:
            error = self._startup_error
            self.stop()
            raise HostIPCError(
                "E_IPC_PIPE_START",
                f"Named Pipe listener startup failed ({type(error).__name__}): {error}",
            )

    def _mark_ready(self, handle) -> None:
        try:
            dacl = inspect_pipe_dacl_allowed_sids(handle)
            if set(dacl) != {self.expected_user_sid, "S-1-5-18"}:
                raise HostIPCError(
                    "E_IPC_DACL",
                    f"Created Named Pipe DACL SID set mismatch: {dacl!r}.",
                )
            with self._state_lock:
                self._observed_dacl_sids = dacl
                self._ready_count += 1
                if self._ready_count >= 2:
                    self._ready.set()
        except BaseException as exc:
            with self._state_lock:
                self._startup_error = exc
                self._ready.set()
            raise

    def _listen(self, pipe_name: str, priority: bool) -> None:
        kernel32 = _kernel32()
        while not self._stop_event.is_set():
            handle = None
            try:
                handle = _create_pipe(kernel32, pipe_name, self.expected_user_sid)
                self._mark_ready(handle)
                if not _connect_nonblocking(kernel32, handle, self._stop_event):
                    break
                with self._state_lock:
                    active = self._active_priority if priority else self._active_normal
                    limit = 4 if priority else self.max_connections
                    if active >= limit:
                        reject = True
                    else:
                        reject = False
                        if priority:
                            self._active_priority += 1
                        else:
                            self._active_normal += 1
                if reject:
                    kernel32.DisconnectNamedPipe(handle)
                    continue
                worker = threading.Thread(
                    target=self._serve_connection,
                    args=(handle, priority),
                    name="SkyfallPipeStopWorker" if priority else "SkyfallPipeWorker",
                    daemon=True,
                )
                with self._state_lock:
                    self._worker_threads.add(worker)
                    self._worker_handles.add(_hval(handle))
                worker.start()
                handle = None
            except BaseException as exc:
                if not self._stop_event.is_set():
                    with self._state_lock:
                        self._startup_error = exc
                        self._ready.set()
                    # Do not spin forever on a broken listener or ACL failure.
                    self._stop_event.set()
                break
            finally:
                if handle:
                    try:
                        kernel32.CloseHandle(handle)
                    except Exception:
                        pass

    def _serve_connection(self, handle, priority: bool) -> None:
        kernel32 = _kernel32()
        try:
            deadline = time.monotonic() + self.request_timeout_seconds
            raw = _read_one_frame(kernel32, handle, deadline)
            try:
                client_pid = verify_named_pipe_client(handle, self.expected_user_sid)
            except WindowsSecurityError as exc:
                raise HostIPCError("E_IPC_IDENTITY", str(exc)) from None
            if self.on_authenticated_client is not None:
                self.on_authenticated_client(handle, client_pid)
            request_document = decode_frame(raw)
            request_id = request_document.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                raise HostIPCError("E_IPC_SCHEMA", "IPC request has no valid request_id.")
            response = self.dispatch_frame(raw)
            if not isinstance(response, (bytes, bytearray)):
                raise HostIPCError("E_IPC_RESPONSE", "Central Host handler returned a non-byte response.")
            response_bytes = bytes(response)
            # Enforce the same framing, 64 KiB cap and request correlation on
            # responses as on requests before any bytes are sent to the client.
            _validate_response(response_bytes, request_id)
            _write_all(kernel32, handle, response_bytes, deadline)
            # DisconnectNamedPipe can discard bytes still buffered for the
            # client. FlushFileBuffers guarantees the client has consumed the
            # full response before the server disconnects. A watchdog cancels
            # the synchronous flush at the request deadline.
            thread_id = kernel32.GetCurrentThreadId()
            thread_handle = kernel32.OpenThread(0x0001, False, thread_id)  # THREAD_TERMINATE for CancelSynchronousIo
            if not thread_handle:
                raise HostIPCError("E_IPC_FLUSH", "Could not obtain a cancellable handle for response flushing.")
            flush_done = threading.Event()

            def cancel_flush_at_deadline():
                remaining = max(0.0, deadline - time.monotonic())
                if not flush_done.wait(remaining):
                    kernel32.CancelSynchronousIo(thread_handle)

            watchdog = threading.Thread(
                target=cancel_flush_at_deadline,
                name="SkyfallPipeFlushWatchdog",
                daemon=True,
            )
            watchdog.start()
            try:
                if not kernel32.FlushFileBuffers(handle):
                    error = ctypes.get_last_error()
                    code = "E_IPC_TIMEOUT" if error == 995 else "E_IPC_FLUSH"
                    raise HostIPCError(code, f"Named Pipe response flush failed (winerror={error}).")
            finally:
                flush_done.set()
                watchdog.join(0.1)
                kernel32.CloseHandle(thread_handle)
        except (HostIPCError, WindowsSecurityError):
            # Unauthenticated or malformed clients are disconnected without a
            # response. This avoids disclosing protocol or identity details.
            pass
        except Exception:
            pass
        finally:
            try:
                kernel32.DisconnectNamedPipe(handle)
            except Exception:
                pass
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass
            current = threading.current_thread()
            with self._state_lock:
                self._worker_threads.discard(current)
                self._worker_handles.discard(_hval(handle))
                if priority:
                    self._active_priority = max(0, self._active_priority - 1)
                else:
                    self._active_normal = max(0, self._active_normal - 1)

    def stop(self, *, timeout_seconds: float = 2.0) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds < 0
        ):
            raise HostIPCError("E_IPC_CONFIG", "stop timeout must be a non-negative number.")
        deadline = time.monotonic() + float(timeout_seconds)
        self._stop_event.set()
        current = threading.current_thread()
        with self._state_lock:
            listeners = tuple(self._listener_threads)
            workers = tuple(self._worker_threads)
            handles = tuple(self._worker_handles)
        kernel32 = _kernel32()
        # Closing active client handles wakes nonblocking read/write loops.
        for value in handles:
            try:
                kernel32.DisconnectNamedPipe(wintypes.HANDLE(value))
            except Exception:
                pass
        for thread in listeners:
            if thread is not current:
                thread.join(max(0.0, deadline - time.monotonic()))
        for thread in workers:
            if thread is not current:
                thread.join(max(0.0, deadline - time.monotonic()))
        with self._state_lock:
            self._listener_threads.clear()

    def join(self, timeout: float | None = None) -> None:
        for thread in tuple(self._listener_threads):
            thread.join(timeout)


class WindowsNamedPipeClient:
    """Reconnect-per-call client for the authoritative per-user Windows Host."""

    def __init__(
        self,
        *,
        pipe_name: str | None = None,
        user_sid: str | None = None,
        timeout_seconds: float = 30.0,
    ):
        _require_windows()
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise HostIPCError("E_IPC_CONFIG", "timeout_seconds must be positive.")
        self.user_sid = user_sid or current_user_sid()
        self.pipe_name = pipe_name or windows_pipe_name(self.user_sid)
        self.timeout_seconds = float(timeout_seconds)

    def call(
        self,
        operation: str,
        payload: dict | None = None,
        *,
        request_id: str | None = None,
    ) -> IPCResponse:
        from uuid import uuid4
        from .host_ipc import ALLOWED_IPC_OPERATIONS

        if operation not in ALLOWED_IPC_OPERATIONS:
            raise HostIPCError("E_IPC_OPERATION", "IPC operation is not in the allowlist.")
        rid = request_id or uuid4().hex
        raw = encode_frame(IPCRequest(
            protocol_version=IPC_PROTOCOL_VERSION,
            message_type="request",
            request_id=rid,
            operation=operation,
            payload=dict(payload or {}),
        ).to_dict())
        pipe = self.pipe_name + ".priority" if operation in HIGH_PRIORITY_OPERATIONS else self.pipe_name
        deadline = time.monotonic() + self.timeout_seconds
        kernel32 = _kernel32()
        handle = None
        try:
            timeout_ms = max(1, int(self.timeout_seconds * 1000))
            while True:
                if time.monotonic() >= deadline:
                    raise HostIPCError("E_HOST_UNAVAILABLE", "Central Host Named Pipe is unavailable.")
                if kernel32.WaitNamedPipeW(pipe, min(timeout_ms, 100)):
                    break
                error = ctypes.get_last_error()
                if error not in (_ERROR_FILE_NOT_FOUND, _ERROR_SEM_TIMEOUT, _ERROR_PIPE_BUSY):
                    if error == _ERROR_ACCESS_DENIED:
                        raise HostIPCError("E_IPC_DENIED", "Windows denied access to the Central Host pipe.")
                    raise HostIPCError("E_HOST_UNAVAILABLE", f"Central Host pipe wait failed (winerror={error}).")
                time.sleep(0.02)
            # A listener is recreated after every accepted connection. A
            # successful WaitNamedPipe can race that replacement; retry
            # ERROR_PIPE_BUSY within the original deadline instead of treating
            # this normal concurrency window as a transport failure.
            while True:
                handle = kernel32.CreateFileW(
                    pipe, _GENERIC_READ | _GENERIC_WRITE, 0, None,
                    _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None,
                )
                if handle and _hval(handle) != _INVALID_HANDLE_VALUE:
                    break
                error = ctypes.get_last_error()
                if error == _ERROR_PIPE_BUSY:
                    if time.monotonic() >= deadline:
                        raise HostIPCError(
                            "E_HOST_UNAVAILABLE",
                            "Central Host pipe remained busy until the request deadline.",
                        )
                    kernel32.WaitNamedPipeW(pipe, 100)
                    continue
                code = "E_IPC_DENIED" if error == _ERROR_ACCESS_DENIED else "E_HOST_UNAVAILABLE"
                raise HostIPCError(code, f"Could not open the Central Host pipe (winerror={error}).")
            mode = wintypes.DWORD(_PIPE_READMODE_BYTE | _PIPE_NOWAIT)
            if not kernel32.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
                error = ctypes.get_last_error()
                raise HostIPCError("E_IPC_PIPE_MODE", f"Could not set byte-mode IPC (winerror={error}).")
            _write_all(kernel32, handle, raw, deadline)
            response_raw = _read_one_frame(kernel32, handle, deadline)
            return _validate_response(response_raw, rid)
        finally:
            if handle and _hval(handle) != _INVALID_HANDLE_VALUE:
                kernel32.CloseHandle(handle)


__all__ = ["WindowsNamedPipeClient", "WindowsNamedPipeServer"]
