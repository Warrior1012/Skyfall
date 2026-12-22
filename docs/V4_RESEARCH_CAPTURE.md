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
