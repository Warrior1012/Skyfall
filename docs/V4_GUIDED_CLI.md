# Skyfall V4 Guided CLI

## Start

From the repository root, install dependencies and run:

```powershell
python -m pip install -r requirements-dev.txt
python skyfall_v4.py
```

Ollama must be running locally and the configured model must already be available.
Fresh installs default to PRIVATE mode. The V4 host injects only the local Ollama
generator; there is no cloud fallback.

## Task flow

1. Enter a task in Hindi, Hinglish, or English.
2. Skyfall asks local Ollama for a bounded JSON proposal.
3. The strict validator checks every skill, parameter, dependency and output ref.
4. Review the printed plan and type `RUN` to execute it.
5. The deterministic PolicyGate recomputes risk immediately before each action.
6. L2 actions require typed `YES`; L3 actions require typed `APPROVE` at the
   individual node. Voice is not an approval channel.
7. Actions run sequentially in a task workspace and must pass post-condition
   verification before they are marked complete.

The model cannot choose permissions, approve itself, launch arbitrary shell
commands, or call a cloud model. Malformed proposals are rejected, not repaired.

## Registered skill families

- **Creator:** Existing V3 FFmpeg, HTML/thumbnail and Blender adapters are scoped
  to the task workspace and use strict executable validation.
- **Presentation:** Offline editable PowerPoint generation with fixed layouts,
  bounded text and built-in themes.
- **File import:** `workspace_import_file` imports supported local media, images,
  documents and text files after typed L3 approval. It returns a typed artifact
  ref; raw contents are not placed in the planner prompt.
- **Desktop:** `desktop_inspect_window` observes bounded UIA controls;
  `desktop_click_control` clicks one exact visible/enabled control from a fresh
  snapshot; `desktop_set_edit_text` writes one exact UIA Edit field from a fresh
  snapshot after typed L3 approval and blocks password fields. Keyboard shortcuts,
  app launching and general GUI workflows are not exposed yet.

## Explicit local memory

Memory is separate from task history and is **disabled by default**:

- `:memory on` asks for `ENABLE MEMORY`.
- `:memory off` asks for `DISABLE MEMORY`; saved notes are retained.
- `:remember <text>` asks for `SAVE MEMORY`.
- `:recall <query>` searches only the local FTS5 index.
- `:forget <id>` deletes one note after a matching confirmation.
- `:forget all` asks for `DELETE ALL MEMORY`.

Memory stores only text explicitly entered through `:remember`. It does not
capture conversations, files, OCR, screenshots or audio and never injects saved
notes into planner prompts. The separate SQLite file contains plain text and is
not encrypted by Skyfall. Common credential patterns are rejected, but this is
not a complete secrets detector.

## Recovery and limitations

On startup, interrupted tasks and `outcome_unknown` nodes are reported.
Nothing is automatically replayed. The current CLI does not offer a one-key
resume path; inspect existing artifacts and state before deciding what to do.

Optional voice task dictation is available with `:voice`. It requires typing
`START VOICE`, captures one utterance locally, rejects low/unknown confidence,
and passes the transcript through the normal proposal preview. Audio is held in
memory and discarded. It does not execute commands or approve actions; RUN/YES/
APPROVE still require typed console input.


`coding_propose_edit` accepts one explicitly imported text/code artifact and a
bounded edit request. It returns a candidate file and unified diff inside the
task workspace. It never edits the source or runs code. Review the diff and
apply it manually only after your own checks.

Still unfinished: wake-word/hands-free V4 voice sessions, V4 TTS, multi-file
repository coding, patch application, automated test execution and richer
cross-app Observe–Act–Verify workflows.
Interactive Windows desktop acceptance, physical microphone/SAPI and text entry,
real Edge rendering, Blender and FFmpeg acceptance must still be performed on
the target laptop; hosted CI does not prove those surfaces. Voice dependencies
are optional and installed with `python -m pip install -r requirements-voice.txt`.

## Storage

Task artifacts are stored under `<Skyfall data directory>/v4_workspaces/<plan-id>/`.
V4 plan state uses `v4_*` tables in the existing Skyfall SQLite database.
Opt-in notes are stored separately at `<Skyfall data directory>/v4_memory.sqlite3`.
V1–V3 tables and CLI behavior are preserved.


## Artifact visibility (M20)

After a task finishes, the guided CLI lists the registered artifact paths and
sizes. It resolves every path and verifies that it remains inside that task's
workspace before printing it. Missing, escaped or unregistered paths are not
shown. Skyfall does not automatically open files or launch Explorer.
