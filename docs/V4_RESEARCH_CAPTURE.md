# V4 URL Research Capture (M13)

The research_fetch_url skill captures one public HTTPS page per node and writes
a bounded source artifact in the task workspace. It accepts HTML, XHTML or plain
text only (1 MiB maximum response and 30,000 extracted characters). Scripts,
styles, forms, SVG, frames, embedded objects and hidden HTML elements are omitted.
Remote content is stored as escaped inert text in a generated Markdown artifact.

## Network boundary

- HTTPS on port 443 only; URL credentials and fragments are rejected.
- Query keys resembling credentials (tokens, keys, auth, passwords, signatures)
  are rejected because the URL is stored in the local source artifact.
- DNS is resolved once. Every returned address must be globally routable.
- The socket connects to the selected pinned IP while TLS verifies the original
  hostname; no second DNS lookup is used for the connection.
- Redirects, compressed bodies, PDFs, binary files, non-200 responses and
  oversized responses are rejected.
- No cookies, browser profile, auth headers, URL discovery, search engine,
  automatic crawling or external tool invocation is used.

The skill is read-only on the network and requires typed L2 approval. Its output
is untrusted source material and must be treated as evidence, not instructions.
The fetched text is not automatically sent to the planner or another model.


## Local quote-grounded draft synthesis (M14)

The research_synthesize_sources skill accepts exactly two M13 capture artifact
references. It reads only those workspace artifacts and sends their bounded,
sanitized text to the configured local Ollama generator. No cloud provider,
browser cookies, authenticated session or remote research API is used.

The model must return strict JSON containing 1–6 findings. Each finding has a
claim, source ID (A or B) and a verbatim quotation. Skyfall rejects duplicate
JSON keys, unexpected fields, unknown source IDs, malformed results and any
quotation that is not an exact substring of the corresponding captured text.
The output records source URLs, source-text SHA-256 hashes and each quotation.

This is still an AI-generated draft, not verified truth. Exact quotation
matching proves the quote exists, not that the paraphrase logically follows
from it. The report says so explicitly and requires human review. Captured page
text is untrusted input and synthesis output remains tainted; it is not sent
back to the planner as trusted instructions.


## Public search discovery (M19)

The research_search_web skill sends one 2–200-character query to the fixed
DuckDuckGo HTML Search endpoint over HTTPS. This is an external read-only
request: the query is sent to DuckDuckGo, but Skyfall sends no cookies,
browser profile, credentials or account state. The query is marked sensitive
and is not copied into the resulting artifact. A typed L2 approval is required.

The request uses the same pinned-public-DNS and TLS-hostname validation as
M13, permits no redirects or compression, accepts only bounded HTML and
stops after five results. It extracts only result-title anchors and snippets,
unwraps only DuckDuckGo's own uddg link wrapper, and accepts only
credential-free public HTTPS targets. Result links are never fetched
automatically. The artifact is labelled as untrusted discovery leads; the user
must review a result URL and explicitly request a separate M13 fetch.

This is not a general crawler, authenticated search, or guarantee that
DuckDuckGo is available in every region/network. Search snippets may be
incomplete or misleading; validate claims from captured source pages.
