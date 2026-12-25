# Supported applications and workflow compatibility

This matrix is intentionally conservative. A Windows application is not considered supported merely because Skyfall can see its window or because it exposes some UI Automation (UIA) elements.

## Current compatibility matrix

| Application or surface | Current status | Boundary |
|---|---|---|
| Windows desktop and UIA | Platform target; automated contract coverage exists | Exact current-window UIA controls only. Requires fresh evidence, unambiguous target identity and policy approval. |
| Notepad | Automated smoke-test target; not yet certified for a general release | Simple non-sensitive UIA workflows only. Physical acceptance on the release build remains outstanding. |
| File Explorer and common file dialogs | Not certified | Path, focus, duplicate-dialog and elevation behaviour require workflow-specific acceptance. |
| Microsoft Edge, Chrome and Brave | Not certified | Browser URL privacy, password fields, profile isolation and navigation flows need explicit acceptance. |
| Microsoft Office applications | Not certified | No broad support claim for documents, spreadsheets, presentations or protected views. |
| Blender, Adobe and other creative applications | Not certified for general UI automation | Dedicated creator scripts/adapters are distinct from universal UI control and must be validated per workflow. |
| Games, remote desktops, elevated applications and secure desktop | Unsupported for LIVE automation | These surfaces are outside the current safe interaction contract. |

## What a supported workflow means

A workflow may be marked supported only when all of the following exist for the exact application and documented workflow:

1. A narrowly described task boundary and known side effects.
2. Automated regression tests covering correct targeting, ambiguity, stale observations, cancellation, approval and postcondition failure.
3. A real Windows integration test for the application build and Windows version in the support statement.
4. A manual acceptance record for the target display/DPI setup and the relevant input/Stop controls.
5. A known-limitations entry and a repeatable failure/recovery path.

The current V4 hybrid runtime is UIA-first. OCR and geometry hints are read-only and cannot authorize clicks. Unsupported, password-bearing, ambiguous or stale controls must be rejected. A passing unit test or an open application window is not enough to certify an application.

## How to report compatibility

Release notes must identify the exact app, workflow and test evidence. Prefer wording such as "Notepad: tested for opening a plain-text document and entering non-sensitive text" over "supports all Windows applications." Remove an entry from the supported list if a later regression invalidates its evidence.
