# Architecture

The flow is `collect → score → enrich → evidence → cards → synthesize → write`. Each
stage has an atomic JSON checkpoint and list-shaped stages also write JSONL.
Local-model tasks cache individually, so interruption does not repeat finished
items. A nonblocking file lock prevents two writers for the same window.
Imported collection contents participate in the run signature; a changed source
collection cannot silently reuse an earlier weekly run's checkpoints.
Configured filesystem paths are outside the paid computation signature. Saved
manifests with a top-level run directory normalize to the same computation
identity as the `[paths]` layout.

## Cost boundary

Before dispatch, a durable ledger reserves a request and its conservative cost.
The raw response is written before the ledger is marked complete. Resume uses
the raw response even if interrupted between these writes. An entry without a
response is ambiguous and blocks automatic retry. A failed cached response
fails again without making another request. No provider HTTP retry is implicit.

Pagination, query count, watchlist size, and global request/cost limits bound
collection. Enrichment selects only top relevant items; exhausted enrichment
budgets retain search text and record the gap. Collection failure is explicit
and cannot silently become a complete digest. When both Twitter and XHS are
enabled and TikHub returns an explicitly unbilled HTTP 400 failure for one
source, collection records the coverage gap in `coverage.json` and continues
with the surviving source; single-source, two-source failure, billed, auth, or
budget failures still stop collection.

The ledger reports per-endpoint reservations rather than a provider billing
statement ($0.005 per TikHub Twitter search page, $0.001 per Twitter detail or
comments request, and $0.01 per TikHub Xiaohongshu request).

## Evidence boundary

The local model scores text, then extracts claims with exact excerpts and source
identifiers. Only excerpts present in the supplied post/comment survive, with
start/end offsets. This verifies attribution, not factual truth. Cards carry
private raw-artifact paths and public source URLs. Compact cards preserve source
authors and publication dates; XHS URLs retain encoded search tokens when present.
Event clustering must form an
exact partition of card IDs; unknown, repeated, or missing IDs fail validation.

The final prompt uses only bounded evidence cards and coverage metadata. Its
UTF-8 byte length conservatively bounds token count for byte-level tokenizers.
Posts, comments, summaries, and cluster labels are untrusted input in every prompt.

## Agent boundary

Only synthesis invokes the optional agent command. It receives a minimal
environment and stdin payload. Provider credentials never enter its environment.
The command is expected to run without tools; the CLI does not enforce a sandbox.
An attempt marker precedes process launch; ambiguous or failed attempts need an
explicit retry flag. A durable digest makes subsequent synthesis a no-op.

## Note boundary

The write stage renders the cached digest with weekly frontmatter and a source
table, then adds its wikilink to the configured existing parent. The run records
its reserved note and parent in `write.json` before creating the note. Exclusive
creation prevents another run's note from being overwritten; a filename collision
gets a numbered sibling. A partial parent-write failure resumes with the same
note, retaining any user edits, without invoking providers or the agent again.
The checkpoint completes only after the parent contains the backlink.

Completed writes are reused without rewriting the note or parent. Once a write
attempt reserves its targets, changed output paths are rejected rather than
relocating notes or leaving the original parent behind. Output paths can change
before the first write while retaining all paid-stage checkpoints.

## CLI automation

The CLI's `--weekly` option selects the previous seven complete UTC days;
explicit dates remain available and cannot be combined with that option.
The resulting window uses the ordinary run identity and resume checkpoints.
The final output keeps the absolute note path and adds scheduler notification
metadata, deriving the vault from the nearest `.obsidian/` ancestor of the
existing output note. Standalone Markdown output has no notification metadata.

## Provider contracts

- TikHub Twitter Web API (`/api/v1/twitter/web/fetch_search_timeline`,
  `fetch_tweet_detail`, `fetch_post_comments`) uses `keyword`, `search_type`,
  and cursor pagination with `TIKHUB_API_KEY`; `from:` constrains watchlists and
  top-level `OR` queries are grouped without double-wrapping existing groups.
- [TikHub Xiaohongshu search](https://docs.tikhub.io/420136398e0) uses page and
  search session identifiers. Search timestamps enforce the requested UTC window
  locally across both sources.
- [TikHub Xiaohongshu comments](https://docs.tikhub.io/420136394e0) and note/tweet
  detail are fetched for selected items only. HTTP success does not override
  upstream failure codes.
