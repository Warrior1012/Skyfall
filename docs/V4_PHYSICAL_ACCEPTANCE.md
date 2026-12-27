# Skyfall V4 physical Windows acceptance

**Status: Not yet run on the target laptop.** Hosted Windows CI passed the
automated suite, but the 19 skipped cases include explicitly opt-in interactive
desktop tests. This checklist is the remaining acceptance work that cannot be
performed from a hosted CI runner.

Use a scratch Windows 11 profile and dummy files only. Do not test with
production repositories, personal accounts, passwords, OTPs, API keys or
payment data. Keep the computer unlocked and in front of you during desktop
tests. Stop immediately if an action targets an unexpected window or control.

## 1. Baseline and startup

From the repository root in PowerShell:

\`\`\`powershell
git status --short
git branch --show-current
python --version
python -m pip install -r requirements-dev.txt
ollama list
python skyfall_v4.py
\`\`\`

Expected:
- The branch is v4-foundation.
- The CLI identifies local Ollama as its planner and states that cloud fallback is disabled.
- The configured local model is present and the CLI reaches the task prompt.
- Startup recovery only reports old states; it does not replay an old task.

Record the Windows version, Python version, Ollama version/model and GPU driver.

## 2. Proposal gate and local-only behavior

Enter a harmless task that proposes an offline artifact, review the full plan,
then type anything other than RUN. Confirm that no action executes.

Repeat with a harmless task and type RUN. Confirm that only registered skills
execute and any L2/L3 action asks for its exact typed confirmation. Do not
enter YES or APPROVE until you have read the target, parameters and risk.

## 3. Research discovery and source handling

Use a non-sensitive query such as Python packaging documentation. Confirm
that Skyfall displays an L2 approval before the query is sent to DuckDuckGo.
After execution:
- Open the printed search-result artifact path.
- Confirm it contains no copy of the query.
- Confirm it is labelled as untrusted candidates and contains no more than five results.
- Pick one result manually and request a separate public HTTPS fetch.
- Confirm the fetch rejects HTTP, localhost/private destinations, credential-bearing URLs, redirects and binary/PDF responses.

Do not paste secrets or personal identifiers into a search query. DuckDuckGo
receives the search terms; this step is not offline.

## 4. Two-source synthesis

Capture two harmless public pages and use their artifact paths as the two
inputs to a synthesis task. Confirm:
- Local Ollama is the only synthesis model.
- Every finding has an exact quotation from its labelled source.
- The artifact states that exact quote matching does not prove the claim follows.
- The output is marked as a draft requiring human review.

Treat any unsupported or misleading paraphrase as a failed acceptance test.

## 5. Imported-file and code-proposal safety

Create two disposable UTF-8 source files containing simple functions. Import
each file separately and confirm the typed L3 approval for each import.
Request one coordinated two-file proposal. Confirm:
- The model is local Ollama and the generated output follows the strict schema.
- Two candidate files and one combined diff appear in the printed artifact list.
- The original imported files remain byte-for-byte unchanged.
- The diff maps each candidate to the correct source file.
- Syntax checks pass where applicable, but do not treat syntax checks as proof of correctness.
- No shell, interpreter, build tool or test command is launched.

Manually inspect the entire diff. The workbench is review-only; it does not
apply patches or execute the candidate code.

## 6. Desktop UI Automation

Open a disposable Notepad window containing dummy text. Do not use a window
with credentials, personal data, a password field or a production application.

Test inspection first. Confirm the snapshot contains bounded control metadata
and does not expose the full window title, URL, screenshots, OCR or field
values. Then test one exact UIA Edit text entry:
- The selected control appears exactly once in a fresh snapshot.
- Skyfall asks for typed L3 approval.
- Text is written through UIA, not keystroke simulation or clipboard.
- The exact value is read back in memory and is not included in the result.
- Changing focus/window/control after inspection causes the action to refuse.

Test a benign button click only on a scratch window. Confirm stale snapshots
and ambiguous control names are rejected.

Do not test app launching, arbitrary keyboard shortcuts, browser navigation or
coordinate clicking: those are intentionally not exposed in this V4 branch.

## 7. One-shot voice dictation

Install optional dependencies only if you intend to test microphone support:

\`\`\`powershell
python -m pip install -r requirements-voice.txt
\`\`\`

In the CLI, type :voice, then type START VOICE. Speak a harmless task.
Confirm that:
- The microphone does not open before the typed opt-in.
- One utterance is captured and the transcript is displayed with confidence.
- Low/unknown confidence is rejected.
- No audio recording is saved as a task artifact.
- The transcript only becomes a proposal; RUN and all approvals still require typing.

Wake-word/hands-free sessions and V4 TTS are not included in this branch.

## 8. Creator and hardware checks

Only use scratch output directories. Test the HTML and PowerPoint creator
skills. If installed, separately test FFmpeg and Blender output generation.
Check task cancellation and GPU lease release while monitoring Task Manager.
Confirm no process remains after a cancelled task and no interrupted
non-idempotent task is automatically replayed.

## 9. Privacy, artifacts and recovery

Run one harmless task with history disabled and verify sensitive parameters
and outputs are not persisted. Confirm that artifacts still appear in the
CLI only as registered paths inside the task workspace. Try a deliberately
invalid/missing artifact path and confirm it is not printed.

Interrupt a disposable non-idempotent task at a safe test point. On the next
startup, confirm recovery reports it but does not replay it. Reconcile any
outcome_unknown operation manually before doing anything else.

## Acceptance record

Mark each section Pass/Fail/Not tested and attach only non-sensitive logs.
A failed or skipped interactive check means the feature is not physically
accepted, even when hosted CI is green.
