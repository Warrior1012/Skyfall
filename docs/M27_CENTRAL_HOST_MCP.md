# M27: Persistent Central Host and Secure MCP Gateway

## Status and branch

M27 is integrated into `integration/v4-release` through [integration PR #26](https://github.com/Warrior1012/Skyfall/pull/26), using the implementation reviewed in [PR #23](https://github.com/Warrior1012/Skyfall/pull/23). These instructions and APIs apply to `integration/v4-release` and descendants that contain the integration. The work is not assumed to exist on `main` or `v4-hybrid-runtime`.

M27 is a software/process-boundary milestone. Interactive desktop acceptance for a real UIA workflow is a separate V4/Windows acceptance activity and is not a prerequisite for the Host, IPC or MCP transport tests.

### Verified implementation status

The M27 software definition of done is complete. The milestone's focused and full Windows/Python 3.11 evidence is summarized in [PROJECT_STATUS.md](PROJECT_STATUS.md). Earlier M27 PR #23 CI counts are historical and are not the current integrated-branch test result:

- The implementation includes focused Named Pipe, DACL, token impersonation, SID validation, mutex contention/abandoned-owner recovery, separate-process lifecycle/restart, reconnect, real SDK stdio/Streamable HTTP clients, concurrent MCP clients and priority Stop tests.
- Use the latest `integration/v4-release` Windows workflow as the authoritative combined-branch result.

The skipped tests are POSIX-only checks and interactive-desktop M26 smoke tests. The M27 Named Pipe, DACL, token impersonation, SID validation, mutex contention/abandoned-owner recovery, separate-process lifecycle/restart, reconnect, real SDK stdio/Streamable HTTP clients, concurrent MCP clients and priority Stop tests executed on the Windows runner. Physical target-laptop UIA/multi-monitor acceptance remains separate and is not a software completion gate.

## Process and authority model

```text
MCP client (stdio subprocess or loopback HTTP client)
                  |
        official MCP SDK v2 Gateway
                  |
       WindowsNamedPipeClient
                  |
  ordinary pipe / dedicated priority pipe
                  |
         WindowsNamedPipeServer
                  |
       SkyfallCentralHost process
                  |
          one V4Session
    PolicyGate / StateStore / Workspace
    ApprovalReviewManager / TaskController
       active desktop runtime / SessionVault
```

The independent `orchestrator.central_host_process` owns the only production V4Session and the corresponding PolicyGate, StateStore, Executor, approval ledger, Stop authority, task controller and active task-scoped SessionVault. A Gateway process owns none of these. It constructs only a native Named Pipe client and the official MCP server adapter. It never starts another V4Session if the Host is unavailable.

The existing `V4Session` owns the DAG Executor and its V4 session services. The active hybrid desktop runtime and its SessionVault are created under the Central Host's `SkyfallMCPDesktopHost` and live only in that Host process. The Host closes the runtime and clears both task-scoped and session-managed secrets during shutdown.

The Host is not a sandbox. Actions run with the interactive Windows user's permissions and remain subject to existing V4 PolicyGate, typed approval, privacy and task-scope enforcement.

## Installation and startup

Use Python 3.11 and install the pinned dependencies:

```powershell
git fetch origin
git switch --track origin/agent/m27-central-host
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m pip check
```

Start the persistent Host from a dedicated PowerShell window:

```powershell
python -m orchestrator.central_host_process
```

The Host acquires the per-user mutex before creating the V4Session. It then runs the V4 startup recovery scan to reclassify leftover running nodes as interrupted or outcome-unknown; this scan never resumes or dispatches work. Only after recovery scanning and desktop-service initialization does it create the two Named Pipe listeners and accept requests. Health is available through the Gateway or an IPC health request. The Host is intended to stay up while one or more MCP Gateway clients connect and disconnect.

To request a graceful Host shutdown from another terminal:

```powershell
python -m orchestrator.central_host_process --shutdown
```

The shutdown command uses the high-priority pipe and waits for the Host's acknowledgement. Ctrl+C or a process termination signal also enters the normal cleanup path. On shutdown the Host stops new requests, cancels the active desktop task, closes visible Stop controls, clears ephemeral secrets, closes the V4Session and releases the named mutex.

## Per-user single-instance ownership

On Windows, `SingleInstanceLock` derives a stable mutex suffix from SHA-256 of the current process token's user SID. It creates a `Global\Skyfall.CentralHost.<sid-hash>` kernel mutex with a protected DACL granting access only to that SID and LocalSystem. This avoids per-user name collisions and prevents unrelated users from taking ownership.

`WaitForSingleObject` handles `WAIT_OBJECT_0` and `WAIT_ABANDONED` as successful ownership. An abandoned mutex means the prior process exited without release; the new Host becomes owner and constructs a fresh V4Session, then relies on the existing V4 StateStore/recovery scan for persisted task state. Mutex ownership is released by the acquiring thread during normal shutdown. Windows releases ownership automatically if the process crashes. Non-Windows unit tests retain a portable file-lock fallback; that is not the Windows production implementation.

## Named Pipe IPC protocol

The base pipe name is versioned and per-user:

`\\.\pipe\Skyfall.CentralHost.v1.<normalized-user-SID>`

The high-priority channel appends `.priority`. The pipe name is a routing convention, not an authentication credential.

Requests and responses preserve the existing versioned JSON protocol:

- Four-byte big-endian unsigned length prefix, followed by UTF-8 JSON.
- Maximum encoded JSON body: 65,536 bytes (64 KiB).
- Protocol version: `1.0`.
- Strict object schema and field allowlists; duplicate JSON keys, non-finite values, invalid UTF-8, malformed frames, unsupported versions and unknown operations are rejected.
- A bounded replay guard rejects duplicate request IDs during the Host process lifetime.
- Responses must match the request ID and supported protocol version.

The transport uses byte-mode pipes. Reads and writes loop over partial chunks, so a frame can span multiple Win32 operations. An incomplete frame is bounded by the configured request timeout. Broken pipes, malformed frames and expired requests fail closed and do not poison the listener. A fatal listener/ACL/pipe-creation error is surfaced to the persistent-process supervisor; the Host exits through normal Stop/session cleanup rather than remaining alive with no working IPC endpoint. Listener and worker joins share one shutdown deadline so a slow client cannot multiply shutdown latency by the worker count. Each client call opens a fresh connection; a later call naturally reconnects after a Host restart. An in-flight request with an ambiguous disconnect is not silently replayed.

Ordinary requests use the normal pipe. `skyfall_stop` and the internal `host_shutdown` operation use a separate listener and priority pipe. The Host dispatches these operations without acquiring the ordinary request lock. The priority server has its own worker capacity, so a normal request blocked in desktop/UIA work does not prevent Stop from reaching the Host. A later proposal clears task-level Stop only after it acquires the ordinary request lock; this prevents a newly queued proposal from clearing the Stop signal before an already-running request has observed cancellation.

## Windows pipe security

The server creates the pipe with `PIPE_REJECT_REMOTE_CLIENTS` and a protected, explicit security descriptor. Before embedding a SID in SDDL, the security module validates canonical decimal SID syntax so user-controlled text cannot inject additional ACEs. The DACL grants access only to the actual intended Windows user SID and LocalSystem. The Host reads the created pipe object's DACL back from Windows and fails startup if the ACL does not match this exact allowlist or contains additional allowed principals.

After a client sends its first frame, the server obtains the client PID using `GetNamedPipeClientProcessId`, then calls `ImpersonateNamedPipeClient` and opens the impersonated thread token with `OpenThreadToken`. The SID read from that token via `GetTokenInformation(TokenUser)` must equal the configured user SID. As defense-in-depth, the server opens the OS-reported client process and verifies that its primary token SID equals the impersonated token SID. A PID supplied in a JSON request, the pipe name, or a Python callback is never used as authentication.

`RevertToSelf` is called in a guaranteed `finally` cleanup path on both success and failure. Failure to impersonate, open/read tokens, compare SIDs, query the PID, or revert impersonation closes the client connection and fails closed. The server does not return protocol errors to an unauthenticated client.

## Official MCP SDK v2 Gateway

`mcp==2.4.1` is pinned in `requirements.txt`. The Gateway registers exactly six tools:

| Tool | Behavior |
|---|---|
| `skyfall_host_health` | Non-sensitive Host lifecycle and health metadata. |
| `skyfall_status` | Non-sensitive runtime status. |
| `skyfall_observe` | Privacy-filtered observation summary only; no screenshots or raw UI field values. |
| `skyfall_propose` | Creates one bounded proposal. It never executes or approves an action. |
| `skyfall_execute_authorized` | Requests visible Host-side human approval for every MCP risk level, then dispatches only after the single-use PolicyGate receipt is consumed. The MCP client cannot mint or consume a receipt. |
| `skyfall_stop` | High-priority Stop request through the priority pipe. |

### stdio

Start the Gateway as the stdio MCP server:

```powershell
python -m orchestrator.mcp_gateway --transport stdio
```

The official SDK owns MCP framing and lifecycle on stdin/stdout. Diagnostic messages are kept off the MCP protocol stream. The Gateway connects to the existing Host over Named Pipe IPC. If the pipe cannot be reached, startup/requests fail; no in-process Host is created.

`python -m orchestrator.mcp_stdio` remains as a compatibility alias to the official stdio Gateway. It no longer starts its own desktop Host or V4Session.

### Streamable HTTP

Generate a random 256-bit token as hexadecimal and keep it in the environment:

```powershell
$env:SKYFALL_MCP_HTTP_TOKEN = python -c "import secrets; print(secrets.token_hex(32))"
python -m orchestrator.mcp_gateway --transport streamable-http --port 8765
```

The Gateway requires a bearer token of at least 64 hexadecimal characters. It refuses to accept credentials on the process command line. Uvicorn binds only to IPv4 loopback (`127.0.0.1`), proxy-header trust is disabled, the ASGI boundary verifies that the real peer IP is loopback, and Host and Origin must match the exact local endpoint. The official SDK's `TransportSecuritySettings` additionally enables DNS-rebinding protection with the same explicit Host/Origin allowlist. No wildcard/public bind or unauthenticated HTTP mode is provided.

Use `http://127.0.0.1:8765/mcp` from a local MCP client and pass `Authorization: Bearer <token>`. Keep the token out of source control, logs and shell history; environment injection is preferred. The token authorizes access to the Gateway but does not replace the Host's human approval or PolicyGate controls.

## Request and failure behavior

- Host unavailable: pipe connection fails with a bounded `E_HOST_UNAVAILABLE`/access error. The Gateway does not start a fallback Host. Start the Host and reconnect.
- Host restarted: later Gateway IPC calls open a new pipe connection and use the new Host process. Replays from an earlier Host process are not accepted as a way to resume an ambiguous action.
- Client disconnect or timeout: the current call fails. The client may make a new request with a new ID after it has inspected the result; no automatic retry of an uncertain desktop action occurs.
- Unsupported protocol version, malformed JSON, unknown operation, oversize frame or repeated request ID: reject the request.
- Stop during normal work: cancel the active desktop controller immediately and schedule native UI/secret cleanup off the ordinary IPC request path.
- Host shutdown during work: use the priority channel, cancel active work, acknowledge shutdown, close listeners and release ownership.
- Crash/abandoned mutex: Windows releases the mutex; the next Host can acquire it and initializes a fresh session. Existing V4 StateStore recovery rules remain authoritative.

## Tests and verification

Windows-only integration tests create and inspect actual Named Pipes and DACLs, impersonate the connected client token, test PID/SID matching and RevertToSelf, contend on and abandon the kernel mutex, connect from a separate Python process, reconnect after server restart, fragment/timeout a frame, send Stop while ordinary work is blocked, launch the actual persistent Host process, and use the official SDK Client against real stdio and Streamable HTTP Gateway subprocesses.

Run the focused tests first, followed by the complete Windows suite:

```powershell
python -m pytest -q tests/test_m27_central_host.py tests/test_mcp_stdio.py tests/test_packaging.py tests/test_v4_executor.py tests/test_secret_vault.py
python -m pytest -q -rs
```

CI skips desktop integration cases that require an interactive user desktop. The M27 transport, DACL, SID, mutex, process, and MCP tests are designed to run on hosted Windows without interactive desktop automation.

## Security limitations

- Skyfall is not a Windows sandbox. An authenticated same-user local process can request tools exposed by the Gateway, but high-risk actions still require visible Host-side human approval.
- Per-user SID ACLs protect against other local Windows users and remote pipe clients; they do not isolate hostile processes already running as the same user.
- HTTP bearer tokens protect local Gateway access but are not a substitute for the Windows Named Pipe token check or the V4 approval ledger.
- Process termination can interrupt a response after an operation has begun. Ambiguous desktop actions are not automatically replayed.
- M27 does not add cloud execution or any paid dependency. The existing local-first V4 provider/policy path and configured monthly budget remain unchanged.



## Final M27 hardening notes

The final implementation also guards the operational edges found in the last audit: SID text is validated before SDDL interpolation; every response is schema/size/correlation checked by the server; a fresh proposal cannot clear Stop until prior serialized work has observed it; fatal listener failures stop the persistent Host cleanly; and startup performs a recovery scan without auto-resuming interrupted actions. These controls supplement the real Windows integration tests above, rather than replacing them with mocks.
