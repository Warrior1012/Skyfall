# V4 Creator Adapters

The V4 creator adapters wrap the existing V3 FFmpeg, HTML/thumbnail and Blender
implementations. They do not reimplement media processing.

All creator outputs are scoped to the active task workspace using a context-local
root override. With no V4 scope active, V1-V3 continue using the original global
creator directory and their command grammar.

V4 creator actions:
- video info, trim, audio extraction, vertical conversion, compression and frame extraction
- offline HTML landing, portfolio and links pages
- local thumbnail rendering; an optional image must already be in the workspace
- Blender robot, hero and creature templates; opening the Blender UI is disabled

V4 media inputs must be existing workspace artifacts. Arbitrary filesystem paths
from model output are never passed to FFmpeg. Creator output paths are checked
against the task workspace, per-artifact limit and total workspace quota. The
adapter performs a free-disk preflight; it cannot guarantee that third-party
tools will not allocate more temporary disk than estimated.

In V4 scope, executable overrides must be absolute regular executable files with
an expected tool basename, and reparse-point executables are rejected. The
existing V3 command path outside V4 retains its compatibility behavior. Blender
is launched with `--disable-autoexec`, in addition to factory-startup and its
existing bounded process-tree execution.

The V4 runtime requires post-condition verification for every side-effecting
creator skill. FFmpeg, browser rendering and Blender are L3 typed-confirmation
operations; offline HTML generation is L2. Real FFmpeg, Edge thumbnail rendering,
Blender discovery and actual model exports still require manual acceptance on
the target Windows laptop.
