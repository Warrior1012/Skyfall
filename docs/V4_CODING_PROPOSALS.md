# Skyfall V4 local code proposal workbench

## Scope

The coding_propose_edit skill creates a review-only candidate edit for one
explicitly imported UTF-8 text or code file. It is a constrained drafting step,
not an autonomous repository coding agent.

The intended flow is:

1. Explicitly import one local file through workspace_import_file. Import
   requires the existing typed L3 approval and path restrictions.
2. Ask Skyfall to propose a minimal change to that imported artifact.
3. Review the candidate and unified diff saved under the task workspace.
4. Apply the change manually to the project only after reviewing it and running
   the project's normal checks yourself.

## Safety boundaries

- The skill accepts artifact references only under the imports workspace area.
- The local Ollama generator is the only model provider; there is no cloud
  fallback, browser session, network fetch or external API call.
- The source file is treated as untrusted data. Instructions embedded in source
  comments, strings or documentation are not trusted.
- The skill does not overwrite the imported file or any original user file.
- The skill does not execute Python, JavaScript, shell commands, build tools or
  tests. It does not invoke a terminal or arbitrary process.
- Output artifacts are marked untrusted and require human review.
- Common private-key and API-token patterns are rejected before model use and
  again in the proposed output.
- Python, JSON and TOML candidates receive syntax-only validation. This does
  not establish correctness, security, type safety or passing tests.

## Limits

Only one source file is proposed at a time. The source is limited to 12,000
characters, the candidate to 48 KiB, and the model output is strict JSON.
Multi-file dependency analysis, repository indexing, patch application,
bounded test execution, automatic rollback and self-modification are not part
of this milestone. No candidate should be treated as production-ready because
it parses successfully.
