# M24 — Semantic Grounding API

M24 provides observation-local visual candidate IDs, a read-only exact-target
lookup, and an in-memory Set-of-Mark annotation API. It does not implement
desktop input, permissions, approvals, or an alternate action backend.

## Trust and candidate rules

Candidate order is deterministic: eligible UIA controls first, then OCR text,
then OpenCV geometry hints. Each emitted candidate has one contiguous,
observation-local integer ID. UIA candidates are considered actionable only
when the control is visible, enabled, explicitly non-sensitive, has an
allowlisted control type, and does not collide with another normalized label,
duplicate automation identity, or spatially indistinguishable UIA target.

Labels are normalized with Unicode NFKC, whitespace collapse, and case-folding
for matching. Control/format/surrogate characters are rejected. Cross-source
deduplication preserves the higher-trust UIA/OCR record and suppresses repeated
visual regions. An OCR or geometry candidate is **always non-actionable**.
\`quality_score\` is a ranking/confidence value with an explicit \`score_type\`;
geometry scores are heuristics, not probabilities.

Candidate rectangles must be valid and contained by the target window and
virtual desktop. Rectangles may extend beyond the captured crop and are clipped
to the crop before candidate IDs are assigned. The resulting frame and desktop
rectangles are revalidated against the exact \`CoordinateTransform\`.

Snapshots include their transform and a fingerprint over observation identity,
scope, transform and candidate evidence. Lookup, serialization, selection
resolution and annotation validate freshness, contiguous unique IDs, source
contracts, coordinate mapping and the fingerprint before returning data.

## Read-only locate API

\`\`\`python
from orchestrator.perception.som import locate_target

match = locate_target(
    snapshot,
    "Save",
    expected_observation_id=snapshot.observation_id,
    expected_fingerprint=snapshot.fingerprint,
)

print(match.candidate_id, match.source, match.control_type)
print(match.frame_bounds, match.desktop_bounds)
print(match.observation_id, match.fingerprint)
# Locate returns descriptive data only, not an action or permission.
\`\`\`

\`locate_target(snapshot, target_description, ...)\` accepts a bounded 1–200
character target description. It performs normalized exact-label matching;
partial/fuzzy matching is deliberately not used. It raises \`GroundingError\`
for malformed or stale snapshots, identity mismatches, absent targets, and
ambiguous exact matches. The returned \`GroundingMatch\` contains the candidate
ID, source, control type, frame/desktop bounds, observation ID, fingerprint,
and observation identity. It exposes no actionability flag and has no dispatch
behavior.

The optional expected observation ID and fingerprint must be supplied
together. Use them when a caller is carrying identity across an API boundary.
A match sourced from OCR remains a visual hint even when the text match is
unique. A geometry-only candidate has no label and cannot be found by text.

## Read-only annotation API

\`\`\`python
from orchestrator.perception.som import annotate_snapshot

annotated_bgr = annotate_snapshot(
    frame_bgr,
    snapshot,
    expected_observation_id=snapshot.observation_id,
    expected_fingerprint=snapshot.fingerprint,
)
\`\`\`

The API validates a non-empty \`uint8\` BGR NumPy image with three channels,
bounded dimensions and exact width/height equality with the snapshot's capture
transform. It returns a new in-memory image with numbered badges, leaving the
input array untouched. Nothing is written to disk and the API makes no network
or model calls. The result is an image array only, never an executable action.

The existing \`render_som_overlay(frame, snapshot)\` API remains available and
uses the same validations. Existing \`build_som_snapshot\`,
\`SomSnapshot.get_candidate\`, \`SomSnapshot.resolve_selection\`,
\`SomSnapshot.prompt_payload\`, \`SomSnapshot.prompt_candidates\`, and
\`SomSnapshot.as_dict\` contracts are preserved. \`SomSnapshot\` gained an
optional trailing \`transform\` field; the previous six-position constructor
still works, but manually created snapshots without a transform fail closed
when used for locate/annotation/evidence resolution.

## Error behavior and safety boundary

All validation failures raise \`GroundingError\`. Snapshot validity is tied to
the monotonic observation time and TTL. The fingerprint is not a signature or
authorization token; it detects mismatched or mutated in-process evidence. The
existing policy/approval/action path remains responsible for any future
action. OCR and geometry hints cannot be promoted into permissions by these
APIs.

Example offline tests:

\`\`\`powershell
python -m pytest tests/test_som_grounding.py tests/test_visual_perception_som.py tests/test_vision_candidate_selector.py tests/test_grounding_api.py -q
python -m pytest -q
\`\`\`

No claim of physical Windows UIA, foreground-window, DPI, or desktop-driver
acceptance is made by these platform-independent tests.
