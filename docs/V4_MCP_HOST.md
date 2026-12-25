# Skyfall stdio MCP Host (Windows)

The stdio MCP Host owns the same process that runs the local V4 session,
Windows UIA adapter, visible Stop window, typed approval dialog, approval
receipts, and one-action dispatcher.

## Start

From the Skyfall repository root in PowerShell:

```powershell
python -m pip install -r requirements-dev.txt
python -m orchestrator.mcp_stdio
```

Configure your MCP client to launch the command above as a local stdio server.
Do not run it while the interactive Skyfall V4 CLI is already running: both
entry points share the same single-instance lock.

## Tools

- `skyfall_status`: safe Host and pending-action metadata.
- `skyfall_observe`: privacy-filtered metadata only; no screenshots, text labels,
  field values, or clipboard contents.
- `skyfall_propose`: create at most one bounded proposal. It does not execute.
- `skyfall_execute_authorized`: show a visible Windows approval dialog, require
  exact typed confirmation for L2/L3, re-observe the exact target HWND, and
  dispatch exactly one action through the existing V4 safety policy.

There is no arbitrary `skyfall_act`, shell, URL, filesystem, or raw-coordinate
tool. MCP cannot approve itself. L1 is auto-approved only under the existing
V4 policy. L2 requires typed `YES`; L3 requires typed `APPROVE`. Closing or
pressing STOP cancels pending approvals and ends the task.

The stdio process is the desktop Host. Approval requests block that request
until the person approves, denies, or closes the dialog. A headless background
MCP process that has no visible Host UI is not supported.

## Privacy and limits

- PRIVATE mode remains the default and local Ollama is used for planning.
- Optional visual fallback is disabled unless `OLLAMA_VISION_MODEL` is set.
- Approval receipts persist digests/risk/decision/expiry only. Action parameters,
  screenshot bytes, typed values and raw labels are not written into receipts.
- Sensitive typed values stay in the process-local SessionVault and are
  discarded on one-time consumption, expiry, Stop or Host shutdown.
- The Host allows only one pending action at a time; uncertain actions are not
  automatically retried.
- Hosted CI does not replace physical acceptance on the target Windows 11
  laptop. Complete `docs/HYBRID_PHYSICAL_ACCEPTANCE.md` before real use.
