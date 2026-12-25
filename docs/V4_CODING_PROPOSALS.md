# Skyfall V4 local code proposal workbench

## Single-file proposal

The `coding_propose_edit` skill creates a review-only candidate edit for one
explicitly imported UTF-8 text or code file. It never modifies the imported
source or the user's original file.

## Two-file coordinated proposal (M18)

The `coding_propose_bundle` skill accepts exactly two different imported
artifacts. Import each file separately through `workspace_import_file`; each
import requires its existing typed L3 approval. Then pass the two artifact
outputs as the top-level `source_a` and `source_b` parameters to one bundle
node, with a short instruction describing the coordinated change.

The local Ollama response must be strict JSON with exactly two keys, `a` and
`b`. The combined source is limited to 4,000 characters and combined candidate
text to 6,000 characters so the request stays bounded for the configured local
4,096-token context window. The prompt is capped at 60 KiB and generation at
2,048 tokens to match the actual local Ollama adapter. Skyfall validates both
candidates, rejects secret-like content, performs syntax-only checks for
Python/JSON/TOML, records per-file SHA-256 hashes as sensitive metadata, and
writes two candidates plus a combined unified diff under the task workspace.
The verifier rereads both source artifacts, recomputes source and candidate
hashes, and compares the exact regenerated diff before accepting completion.
The source-to-candidate mapping is fixed and cannot be changed by the model.

## Safety boundaries

- Only artifacts under the task workspace's `imports` area are accepted.
- The model receives source contents as explicitly labelled untrusted data.
- Local Ollama is the only model provider; there is no cloud fallback, browser
  session, network fetch or external API call.
- The original imported artifacts are read-only inputs. Candidate files and
  diffs are new workspace artifacts; no repository file is patched in place.
- The skill does not execute Python, JavaScript, shell commands, build tools
  or tests. It does not invoke a terminal or arbitrary process.
- Outputs inherit source taint and require human review.
- Common private-key and API-token patterns are rejected before model use and
  again in generated output.
- Syntax checks do not establish correctness, security, type safety, or
  passing tests. A human must inspect the complete diff and run appropriate
  project checks in a separate trusted environment.

## Limits and deferred work

The bundle skill handles exactly two source files, not an entire repository.
It has bounded source, prompt, candidate and diff sizes. It does not index
repositories, follow imports, resolve dependency graphs, apply patches, run
tests, rollback edits or modify Skyfall's own orchestrator automatically.
Those operations remain deferred until a stronger filesystem/process
isolation model, explicit diff-approval workflow and bounded Windows test-runner
sandbox are implemented.
