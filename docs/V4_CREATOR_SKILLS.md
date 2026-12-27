# V4 Creator Skills (M8a)

## Scope

The first V4 creator adapters intentionally expose only deterministic, offline HTML output:

- `creator_html_page`: landing, portfolio, and links templates.
- `creator_thumbnail_html`: static 1280x720 thumbnail layout as HTML.

They reuse the existing `creator_html.build_page` and
`creator_html.build_thumbnail_html` builders. User text is HTML-escaped and the
result carries a restrictive Content Security Policy. Artifacts are written only
through the task-scoped `Workspace`, are never overwritten, and are verified
before a node is marked complete.

These initial skills do not open a browser, load external images, make network
requests, or execute subprocesses. The thumbnail skill emits the HTML layout;
rendering a PNG is a separate capability that is not exposed yet.

## Deliberately deferred

FFmpeg, browser rendering, and Blender adapters require an additional
process-execution contract: fixed executable identities, validated argument
construction, explicit source-file selection, workspace-confined outputs,
resource quotas, cancellation, and post-condition verification. They must not
be exposed by simply forwarding arbitrary planner parameters to
`creator.run`. They will be added only with dedicated tests and Windows CI.

## Runtime registration

Register `creator_skill_specs()` before freezing the contract registry. After
creating `SkillRuntimeRegistry`, call
`register_creator_skill_bindings(runtime)`, then freeze the runtime registry.
