# Skyfall V4 Guided CLI

## Start

From the repository root, install the declared dependencies and run:

```powershell
python -m pip install -r requirements-dev.txt
python skyfall_v4.py
```

Ollama must be running locally and the configured model must already be available.
Fresh installs default to PRIVATE mode and use only the existing localhost Ollama
provider. This V4 entry point does not call a cloud model or silently fall back.

## Safety flow

1. Enter a task in Hindi, Hinglish, or English.
2. Skyfall asks local Ollama for a bounded JSON plan proposal.
3. The strict validator checks the plan against the frozen registered skill set.
4. The CLI prints all proposed nodes and parameters. Type `RUN` to continue.
5. The deterministic PolicyGate recomputes risk immediately before each action.
6. L2 actions require typed `YES`; L3 actions require typed `APPROVE` at the
   individual node. Voice is not an approval channel.
7. Actions run sequentially inside a task-scoped workspace and must pass their
   post-condition verifier before being marked complete.

The model does not choose permissions, execute tools, create approvals, or call
cloud services. Invalid or unsupported proposals are rejected, not repaired.

## Recovery and limitations

On startup, the session scans interrupted tasks and reports any
`outcome_unknown` operations. It never replays them automatically. The guided
CLI currently reports old tasks but does not yet offer a one-key resume path.

This first host exposes the V3 creator adapters plus offline PowerPoint creation.
Dedicated UIA/desktop skills, voice-front-end integration, artifact import,
research, FTS5 memory and the coding agent remain separate milestones. Actual
FFmpeg, Blender, Edge, microphone, SAPI and interactive desktop acceptance must
still be completed on the target Windows machine.

## Workspace

Task artifacts are stored under the Skyfall data directory in
`v4_workspaces/<plan-id>/`. V4 state tables live in the existing SQLite
database under the `v4_*` namespace; V1-V3 tables are not replaced.


## Local file import

The `workspace_import_file` skill imports supported video/audio, image, PDF,
Office and text files from an absolute local path. It requires typed L3 approval,
rejects network/device paths and protected credential/system folders, streams
the file into the task workspace with a size limit and SHA-256 verification,
and returns only a typed artifact reference. A downstream creator skill can use
that artifact through `ParamRef`; raw file contents are never placed in the
planner prompt.
