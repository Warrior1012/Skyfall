# V4 Workspace File Import (M8c)

The `workspace_import_file` skill is the explicit bridge from a user's local
file into a V4 task workspace. It supports common video/audio, image, PDF,
Office and plain-text formats. Import is L3 typed approval because it reads a
user-selected external file and creates a local artifact.

The import implementation accepts absolute local paths only; rejects UNC/device
paths, symlinks/reparse points, executable formats and protected system or
credential-like locations; enforces per-file and task quotas; streams in bounded
chunks while hashing; verifies the source did not change; fsyncs a temporary
file; stores it under a neutral generated filename; and atomically links a new artifact without overwriting an existing one.

A downstream V3 creator skill can consume the imported `artifact` using
`ParamRef`, for example import → video trim. Imported media is untrusted and
sensitive. It is not inserted into the LLM prompt.


Sensitive source paths and their task objective are redacted from durable history even when general task history is enabled. The original filename is not copied into artifact metadata.
