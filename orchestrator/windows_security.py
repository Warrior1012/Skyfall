"""Native Windows token/SID and object-DACL helpers for M27.

All authorization decisions are based on Windows security tokens and ACLs.
Python callbacks, pipe names and client-supplied process IDs are not identity
credentials.
"""
from __future__ import annotations

import ctypes
import re
import sys
from ctypes import wintypes


class WindowsSecurityError(RuntimeError):
    """Windows could not establish or verify the required OS security boundary."""


TOKEN_QUERY = 0x0008
TOKEN_USER_CLASS = 1
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
ACL_SIZE_INFORMATION_CLASS = 2
ERROR_INSUFFICIENT_BUFFER = 122

# A SID is embedded into an SDDL ACE. Restrict it to canonical decimal SID
# syntax before interpolation so a caller cannot inject additional ACEs.
_SID_TEXT_RE = re.compile(r"S-1-[0-9]+(?:-[0-9]+){1,15}\\Z")


def validate_sid_text(value: str) -> str:
    """Validate canonical decimal Windows SID text before using it in SDDL."""
    if not isinstance(value, str) or not _SID_TEXT_RE.fullmatch(value):
        raise WindowsSecurityError("A canonical Windows SID is required.")
    return value


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", wintypes.WORD),
    ]


def _require_windows() -> None:
    if sys.platform != "win32":
        raise WindowsSecurityError("This security operation requires Windows.")


def _libraries():
    _require_windows()
    return (
        ctypes.WinDLL("kernel32", use_last_error=True),
        ctypes.WinDLL("advapi32", use_last_error=True),
    )


def _handle_value(handle) -> int:
    value = getattr(handle, "value", handle)
    return int(value or 0)


def _token_user_sid(token_handle) -> str:
    kernel32, advapi32 = _libraries()
    get_info = advapi32.GetTokenInformation
    get_info.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    get_info.restype = wintypes.BOOL
    required = wintypes.DWORD(0)
    ctypes.set_last_error(0)
    get_info(token_handle, TOKEN_USER_CLASS, None, 0, ctypes.byref(required))
    if required.value <= 0 or ctypes.get_last_error() != ERROR_INSUFFICIENT_BUFFER:
        raise WindowsSecurityError("Could not determine the Windows token-user buffer size.")
    buffer = ctypes.create_string_buffer(required.value)
    if not get_info(
        token_handle, TOKEN_USER_CLASS, buffer, required.value, ctypes.byref(required),
    ):
        raise WindowsSecurityError("Could not read the Windows token user SID.")
    token_user = ctypes.cast(buffer, ctypes.POINTER(_TOKEN_USER)).contents
    if not token_user.User.Sid:
        raise WindowsSecurityError("Windows token returned an empty user SID.")

    convert = advapi32.ConvertSidToStringSidW
    convert.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
    convert.restype = wintypes.BOOL
    sid_text = wintypes.LPWSTR()
    if not convert(token_user.User.Sid, ctypes.byref(sid_text)):
        raise WindowsSecurityError("Could not convert the Windows token SID.")
    try:
        return ctypes.wstring_at(sid_text)
    finally:
        kernel32.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))


def current_user_sid() -> str:
    """Return the current process token's user SID, not an environment variable."""
    kernel32, advapi32 = _libraries()
    kernel32.GetCurrentProcess.argtypes = ()
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    open_token = advapi32.OpenProcessToken
    open_token.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    open_token.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not open_token(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise WindowsSecurityError("Could not open the current process token.")
    try:
        return _token_user_sid(token)
    finally:
        kernel32.CloseHandle(token)


def build_restricted_security_attributes(user_sid: str):
    """Build a non-inheritable DACL for SYSTEM and one explicit user SID.

    The caller owns the returned descriptor and must call
    free_security_descriptor after CreateNamedPipe/CreateMutex returns.
    """
    kernel32, advapi32 = _libraries()
    user_sid = validate_sid_text(user_sid)
    sddl = f"D:P(A;;GA;;;SY)(A;;GA;;;{user_sid})"
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD),
    )
    convert.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise WindowsSecurityError("Could not create the restrictive Windows security descriptor.")
    attributes = _SECURITY_ATTRIBUTES(
        ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False,
    )
    return attributes, descriptor, sddl


def free_security_descriptor(descriptor) -> None:
    if descriptor:
        kernel32, _ = _libraries()
        kernel32.LocalFree(ctypes.cast(descriptor, ctypes.c_void_p))


def _open_process_user_sid(pid: int) -> str:
    kernel32, advapi32 = _libraries()
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    open_process = kernel32.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    process = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        raise WindowsSecurityError("Could not open the connecting process for PID cross-check.")
    try:
        open_token = advapi32.OpenProcessToken
        open_token.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        open_token.restype = wintypes.BOOL
        token = wintypes.HANDLE()
        if not open_token(process, TOKEN_QUERY, ctypes.byref(token)):
            raise WindowsSecurityError("Could not read the connecting process token.")
        try:
            return _token_user_sid(token)
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(process)


def verify_named_pipe_client(pipe_handle, expected_user_sid: str) -> int:
    """Impersonate the connected pipe client and verify token SID plus PID token.

    The client must send a message before Windows permits server-side
    impersonation. RevertToSelf is executed in a finally block on every path.
    """
    kernel32, advapi32 = _libraries()
    expected_user_sid = validate_sid_text(expected_user_sid)

    kernel32.GetCurrentThread.argtypes = ()
    kernel32.GetCurrentThread.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = ()
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p
    get_pid = kernel32.GetNamedPipeClientProcessId
    get_pid.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG))
    get_pid.restype = wintypes.BOOL
    pid = wintypes.ULONG(0)
    if not get_pid(wintypes.HANDLE(_handle_value(pipe_handle)), ctypes.byref(pid)) or not pid.value:
        raise WindowsSecurityError("Could not obtain the OS-reported Named Pipe client PID.")

    impersonate = advapi32.ImpersonateNamedPipeClient
    impersonate.argtypes = (wintypes.HANDLE,)
    impersonate.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    impersonated = False
    try:
        if not impersonate(wintypes.HANDLE(_handle_value(pipe_handle))):
            raise WindowsSecurityError("Windows refused to impersonate the Named Pipe client.")
        impersonated = True

        get_thread_token = advapi32.OpenThreadToken
        get_thread_token.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
            ctypes.POINTER(wintypes.HANDLE),
        )
        get_thread_token.restype = wintypes.BOOL
        if not get_thread_token(
            kernel32.GetCurrentThread(), TOKEN_QUERY, True, ctypes.byref(token),
        ):
            raise WindowsSecurityError("Could not inspect the impersonated client token.")
        actual_sid = _token_user_sid(token)
        if actual_sid != expected_user_sid:
            raise WindowsSecurityError("Named Pipe client token SID is not the configured user SID.")
        process_sid = _open_process_user_sid(int(pid.value))
        if process_sid != actual_sid:
            raise WindowsSecurityError("Named Pipe client PID token does not match its impersonated token.")
        return int(pid.value)
    finally:
        try:
            if token:
                kernel32.CloseHandle(token)
        finally:
            # The entire impersonation operation is inside this try/finally.
            # Even an OpenThreadToken, TokenUser or PID cross-check exception
            # always returns the worker thread to its process security context.
            if impersonated:
                revert = advapi32.RevertToSelf
                revert.argtypes = ()
                revert.restype = wintypes.BOOL
                if not revert():
                    raise WindowsSecurityError("RevertToSelf failed after Named Pipe client verification.")


def inspect_pipe_dacl_allowed_sids(pipe_handle) -> tuple[str, ...]:
    """Read the actual OS DACL from a connected server pipe for integration tests."""
    kernel32, advapi32 = _libraries()
    get_security = advapi32.GetSecurityInfo
    get_security.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    )
    get_security.restype = wintypes.DWORD
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    result = get_security(
        wintypes.HANDLE(_handle_value(pipe_handle)), SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION, None, None, ctypes.byref(dacl), None,
        ctypes.byref(descriptor),
    )
    if result != 0 or not dacl.value:
        raise WindowsSecurityError(
            f"Could not read the actual Named Pipe DACL (GetSecurityInfo={result}, "
            f"winerror={ctypes.get_last_error()})."
        )
    try:
        acl_info = _ACL_SIZE_INFORMATION()
        get_acl_info = advapi32.GetAclInformation
        get_acl_info.argtypes = (ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int)
        get_acl_info.restype = wintypes.BOOL
        if not get_acl_info(
            dacl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), ACL_SIZE_INFORMATION_CLASS,
        ):
            raise WindowsSecurityError(
                f"Could not inspect the Named Pipe ACL entries (winerror={ctypes.get_last_error()})."
            )
        get_ace = advapi32.GetAce
        get_ace.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
        get_ace.restype = wintypes.BOOL
        convert = advapi32.ConvertSidToStringSidW
        convert.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
        convert.restype = wintypes.BOOL
        values = []
        for index in range(acl_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not get_ace(dacl, index, ctypes.byref(ace_ptr)):
                raise WindowsSecurityError(
                    f"Could not read Named Pipe ACL entry {index} (winerror={ctypes.get_last_error()})."
                )
            header = ctypes.cast(ace_ptr, ctypes.POINTER(_ACE_HEADER)).contents
            if header.AceType != 0:  # ACCESS_ALLOWED_ACE only; deny/object ACEs are not grants.
                continue
            sid_ptr = ctypes.c_void_p(ace_ptr.value + 8)
            text = wintypes.LPWSTR()
            if not convert(sid_ptr, ctypes.byref(text)):
                raise WindowsSecurityError(
                    f"Could not decode Named Pipe ACL SID at entry {index} (winerror={ctypes.get_last_error()})."
                )
            try:
                values.append(ctypes.wstring_at(text))
            finally:
                kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
        return tuple(values)
    finally:
        kernel32.LocalFree(descriptor)
