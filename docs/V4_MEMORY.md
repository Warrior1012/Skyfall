# V4 Opt-In Local Memory (M12)

Memory is **off by default**. It never captures conversations, screenshots,
audio, OCR, task plans or tool outputs automatically. It stores only text the
user explicitly submits with `:remember`. Search results are local FTS5 matches;
they are not automatically inserted into planner prompts or sent to a model.

The memory database is a separate SQLite file under the Skyfall data directory.
It stores notes as plain text and is not encrypted by Skyfall. Protect the Windows
account and device. Common credential-like patterns are rejected, but this is
not a complete secrets detector.

## CLI commands

- `:memory on`: requires typing `ENABLE MEMORY`.
- `:memory off`: requires typing `DISABLE MEMORY`. Existing notes are retained but inaccessible until enabled again.
- `:remember <text>`: requires a second `SAVE MEMORY` confirmation.
- `:recall <query>`: searches locally and returns note IDs/snippets.
- `:forget <id>`: requires typing `DELETE MEMORY <id>`.
- `:forget all`: requires typing `DELETE ALL MEMORY`.

FTS5 uses no embeddings, vector database, cloud inference or network access.
Memory is independent of general task-history retention.
