# V4 Native Presentation Engine (M10)

## Scope

The first presentation skill creates an editable `.pptx` file entirely offline:

- One cover slide plus 1–12 content slides.
- Trusted layouts: bullets, two-column comparison, quote, section divider, and closing.
- Three built-in themes: Midnight, Paper, and Ocean.
- Plain-text content only; no generated code, macros, external images, remote assets, or Office automation.
- The output is written and verified inside the task-scoped Workspace.

The implementation uses `python-pptx`; it does not open PowerPoint, call a browser,
make network requests, or use the GPU. The generated file can be opened in PowerPoint
or imported into Canva for further editing.

## Input shape

The planner supplies `title`, optional `subtitle`, `theme`, and a `slides`
array. Each slide uses one of the fixed schemas validated by the skill:

- `bullets`: `title`, 1–5 `bullets`.
- `two_column`: `title`, both column headings, and 1–4 bullets per column.
- `quote`: `quote`, optional `attribution`.
- `section`: `title`, optional `subtitle`.
- `closing`: `title`, optional 0–3 bullets.

Unknown keys/layouts, empty required text, excessive lengths, and oversized decks
are rejected before writing.

## Safety

Presentation generation is a workspace-only L2 operation. The planner cannot
supply executable paths, arbitrary XML, macros, URLs, or file-system destinations.
All text is inserted as PowerPoint text, not interpreted as HTML or code. The
artifact is reopened by `python-pptx` and slide count/aspect ratio are checked
before the executor marks the node completed.

## Deferred

Image insertion, speaker notes, charts, automatic web research, and browser preview
are not part of this milestone. Those capabilities require separate contracts and
validation rules.
