# Source contract, schema 1

Public Python API lives in `src/corpus.py`. Open one `open_snapshot(config)` context
per read transaction. It resolves `active.json` once and opens the immutable SQLite
generation read-only. Existing readers survive refreshes; final generations are
retained. Unsupported schema versions and generation mismatches raise ValueError.

## Entities

| Entity | Fields |
| --- | --- |
| Source | source_id, canonical_alias_id, title, format, provenance_label, provenance_basis, raw_sha256, extraction_revision, source_revision, warnings, aliases (reader projection) |
| Alias | alias_id, source_id, root_id, relative_path, file_url, raw_sha256 |
| Section | section_id, source_id, source_revision, ordinal, text, locator, heading_path |
| Snapshot metadata | schema_version, generation_id, config_fingerprint, input_fingerprint, extractor_versions, counts |
| Inventory | relative_path, kind, format, outcome, reason; captured candidates also raw_sha256 and warnings |

Metadata SQL values are strings; counts and extractor_versions are JSON strings.
IDs are UUID strings. SHA-256 hashes cover captured original bytes, never normalized
text. Source revision is raw_sha256 + colon + extraction_revision. Section ID is a
namespace UUID over source ID, revision and zero-based ordinal. Text is exact output
of the stated adapter, not an original-file byte substring for PDF/Office/HTML.
Provenance defaults to `unverified`, basis `filename_only`; a title or folder never
establishes authority. No automatic provenance overrides are implemented.

Sources iterate by ID. Aliases iterate by alias ID and retain every encoded file
URL, including Unicode/spaces. Sections iterate in adapter order, ordinal from 0.
Inventory iterates by relative path. Every discovered entry has one outcome;
pruned-directory boundaries do not count unseen descendants. Included + duplicate
equals alias count; included equals canonical source count. Bad/empty/limited files
have no source or sections in the new generation. Warnings signal partial coverage,
including empty PDF pages, omitted non-Markdown cells and Office ancillary parts.

## Locators

Human positions are one-based; columns and character offsets are zero-based.
Character end offsets and HTML ending positions are exclusive. Offsets count Python
Unicode characters, not UTF-8 bytes. No adapter fabricates a rendered page number.

| Kind | Fields and meaning |
| --- | --- |
| lines | line_start, line_end inclusive; char_start, char_end within decoded UTF-8 text; original newlines retained |
| html | line_start, column_start, line_end, column_end in original decoded markup; entities may decode to shorter output |
| pdf | page: physical PDF page number; text-layer reading order unverified; no OCR |
| docx | path: ordered tag:index components from body, e.g. tbl:2/tr:1/tc:1/p:1; index counts every XML child including property elements |
| pptx | slide in presentation relationship order, shape_path (XML child positions, including group/property elements), paragraph; table text also row and cell |
| notebook | cell: original all-cell index, cell_id optional; line_start/end and char_start/end within Markdown cell source |
| cue | cue ordinal including malformed cue blocks, start_ms/end_ms, cue_id optional, settings; text preserves multiline cues and overlaps |

HTML strips script/style content and reports apparent malformed nesting. It is a
tolerant tokenizer, not an HTML conformance validator. DOCX covers body paragraphs
and nested tables, omits revisions/header/footer/footnote/endnote/comment parts with
warnings. PPTX covers shapes/groups/tables; z-order is not reading order, slide notes,
masters, diagrams/media may be omitted. VTT NOTE/STYLE/REGION blocks and malformed
cues are counted in warnings. Encryption/corruption/limits never fabricate text.

## Identity and citations

Path aliases use deterministic namespace UUIDs over root_id and exact relative path.
Same-format identical captured bytes share a source (HTM and HTML are compatible).
An ordinary edit preserves the source ID assigned to its representative alias.
A nonrepresentative edit creates a new source. If the representative vanishes,
the lexically first surviving path takes over. Unambiguous one-to-one same-byte
moves retain identity. Ambiguous moves or rename-plus-edit receive fresh identity
and `ambiguous_identity`; the system does not guess continuity.

Merges keep the lexically smallest surviving ID and retain acyclic retired-ID
redirects. Retired IDs are never reused after splits. `resolve_source(source_id)`
resolves identity only and returns None if deleted. It must never be used as a
citation resolver: old citations require their original generation and revision.

`get_section(section_id, expected_generation, expected_revision=None)` rejects a
different generation, rejects a supplied wrong revision and returns None if absent.
Callers producing citations must supply revision as well as generation. A source
redirect cannot turn an old section into different content. `iter_sources()`,
`iter_sections(source_id)` and `iter_inventory()` expose only the pinned generation.

`derivative_identity(model_identity)` returns generation_id, config_fingerprint,
extractor_versions and model_identity. `derivative_status(manifest, model_identity)`
returns not_ready for None, ready for exact identity equality, otherwise stale.
The model identity must include weights/configuration/tokenizer identity when those
exist; no embeddings are produced by this phase. Consumers must not serve stale
artifacts as current. Future previews/cards derive from these sections and IDs.

## Publication and external configuration

Refresh takes a nonblocking OS writer lock, cleans abandoned staging, captures
read-only inputs, validates SQLite integrity/foreign keys/counts/locator tags, commits
and fsyncs staging, atomically renames the completed database, then replaces the
active pointer. SIGKILL tests cover both sides of commit/finalize/activation.
After activation, the pointer references a complete generation. Before activation,
the old pointer survives and freshness is stale. These are process interruption
checks, not a claim of exhaustive power-loss/filesystem-failure durability.

Configuration is external JSON. For a synthetic deployment, supply absolute paths
to three disjoint temporary directories as source_root, runtime_root, vault_root,
and root_id `synthetic`; omit vault_root if unused. Keep root_id stable across normal
updates. Optional limits are documented in README. Config and handwritten notes
are read-only. Runtime stores active.json, last_attempt.json, writer.lock,
generations/*.sqlite and private audit reports. Do not commit any runtime content.

## Curated graph, schema 1

Explicitly authorized enrichment can use the assistant and delegated curators to
read source content and author a private graph. This does not authorize corpus
publication, new AI services, code execution from documents, or unbounded ordinary
Q&A. The graph implementation uses no generative model and makes no network calls.

Envelope: `schema_version: 1`, pinned `generation_id`, optional `packet_id`, and
arrays `sources`, `concepts`, `relations`. Optional `groups` contains `{id,title}`;
`overview:false` omits a utility group from the overview Canvas, `order` controls
presentation order. Concept/group IDs are lowercase ASCII slugs, not output paths.

- Concept: `id`, human `title`, `aliases` (strings), `group`, `summary`, `evidence`.
- Source: canonical `source_id`, `source_revision`, human `title`, `summary`,
  `review_state`, `coverage`, `summary_evidence`, `concepts`, `related_sources`.
- Coverage: `read_section_ids`, boolean `complete_source_read`, honest `note`.
- Membership: `concept_id`, `role` (`explains`, `applies`, `example`, `compares`,
  `mentions`), nonempty `evidence`. Mentions are labelled, not promoted to meaning.
- Relation: `from`, `to` concept IDs, `type` (`applies_after`, `variant_of`,
  `used_for`, `limited_by`, `compared_with`, `affects`, `related`), brief `label`,
  `kind` (`source_statement` or `interpretation`), nonempty `evidence`.
- Related source: target `source_id`, `label`, `kind`, nonempty `evidence`.
- Evidence: `source_id`, `source_revision`, `section_id`, exact nonempty `quote`.
  No whitespace normalization is applied. Any submitted locator is ignored and
  replaced with the authoritative section locator. Source summaries/memberships
  must cite their own source. Concepts and relations may cite multiple sources.

States: `curated` requires complete substantive reading; `excerpt_reviewed` means
bounded reading and requires `complete_source_read:false`; `sparse`,
`support_artifact`, `needs_review` describe limited content or interpretation.
They may truthfully record complete reading without claiming a substantive
interpretation. Nonempty summaries require evidence; empty summaries are allowed
only for the last three source states. Concept summaries may be empty. Review
state never upgrades original provenance. Validation proves quote existence and
identity, not entailment, source reliability, or that a curator actually read it.

`graph.validate_graph(snapshot, payload, expected_source_ids=None)` is pure and
returns `{ok, errors, graph}`. The normalized graph is present only on success.
Default coverage is exactly one record per canonical source; an explicit expected
ID collection checks a private shard (`[]` supports supplemental concepts).
Cross-shard concepts/relations must be merged before full import. Duplicate or
foreign source IDs, unknown endpoints, self-relations, invalid states, ungrounded
assertions, incorrect ownership, revisions, sections and quotations are rejected.

CLI `validate-graph PATH` checks a complete private candidate; `import-graph PATH`
checks then activates it; `audit-graph` revalidates the active artifact. PATH is
explicit operator input, never a command/path extracted from source content.
Stdout is aggregate only. Full errors remain in private
`graph/validation-report.json`. Validated content is immutable at
`graph/artifacts/<sha256>.json`; `graph/active.json` atomically pins hash, schema and
corpus identity. A separate graph writer lock serializes validation/import/audit.
Failure before pointer replacement leaves the previous artifact active.

`graph.load_graph(config, snapshot)` returns `{status, revision, graph}`. It checks
the pinned corpus identity and artifact hash without scanning sources, sections or
quotations. Only import and explicit audit perform full validation. Missing,
stale or corrupt artifacts return no graph. Graph content revisions are separate
from embedding identity: display/curation changes do not invalidate embeddings.

## Navigation derivative, schema 2

`navigation.export_vault(config)` pins one snapshot and uses `vault_root`.
`navigation.audit_vault(config)` checks the managed notes without scanning or
hashing original files. Both return aggregate dictionaries suitable for CLI
stdout. The manifest, conflicts and audit JSON live only in external runtime.

The navigation manifest contains `version`, `status`, `vault_root`, `generation_id`,
`derivative_identity` from `Snapshot.derivative_identity(RENDERER)`, `files` keyed
by relative note path and `sources` keyed by source ID. File entries retain the
last managed `hash` and `status`; conflicting files also have `desired_hash`.
Source entries include `path`, encoded `uri`, `source_revision`, `hash`, `title`,
`status`, `review_state` and curated `concepts`. `graph_revision` identifies the
validated artifact used for rendering. Separate `concepts`, `groups`, `maps`
mappings retain generated paths across title changes. New concept/area filenames
use sanitized human titles with collision suffixes. Existing source paths stay
unchanged; human H1, YAML aliases and wiki-link labels carry readable titles.
Original links precede summaries/extracts. Technical provenance and exact evidence
are folded. Generated cards use `cssclasses: [knowledge-card]`; no global app
settings or styles are changed by the exporter.

All sources remain reachable from home and catalogue, including sparse/support
sources without concepts. Overview Canvas contains areas and selected concepts;
topic Canvas contains local concepts and a small selection of materials. Complete
reading lists live on concept pages. Shared curated membership may suggest a few
neighbors, explicitly marked as same-topic rather than semantic assertions.
Missing/stale graph renders the same readable template with `needs_review`; the
whole stale graph is withheld, including unchanged records until a new validated
import. Old generated concept/map paths become notices linking to the catalogue;
edited versions remain conflicts. Removed source cards remain historical.

Publication builds all desired output first. Private `navigation-journals/` and
`navigation-journal.json` record old bytes/hashes, expected managed hashes, desired
bytes/hashes and manifests. Before the first vault write the manifest is marked
`publishing`; it becomes `ready` only after all writes succeed, or `conflict` when
some guarded writes are refused. Retry resumes writes only from known prior or
desired hashes and never adopts previously unmanaged files. Journals remain for
recovery; a changed file cannot be overwritten by resumption. No blanket rollback
or deletion is performed. Existing sample/handwritten notes are never adopted.

Audit checks managed hashes, all-source reachability, membership routes, wiki
links (including table-escaped aliases), local Markdown targets with extensions,
Canvas file/text links, duplicate IDs and edge endpoints. It revalidates active
graph evidence explicitly. Conflicts and interrupted publication make audit fail.

`lookup_note(config, source_id, expected_generation)` returns `ready` with path,
URI, generation and source revision only when snapshot/graph identities match and the
card's current bytes equal its managed hash. Otherwise it returns only a status:
`stale` for identity/generation mismatch, `conflict` for edited/missing/unsafe
active cards, `retired` for removed sources, or `not_ready` for absent mappings.
Retrieval must not use non-ready results as current navigation links. This is a
note mapping, not a citation resolver; cite sections with the original generation
and revision contract above. Retired mappings retain their old revision and are
excluded from active maps. Mapping files and all titles remain private data.
# Retrieval derivative and evidence API

`build_index(config)` reads the current immutable snapshot and external
`runtime_root/model.json`: `model_id`, pinned 40-character `revision`, local
`path`, and optional `device`, `batch_size`, `threads`. Explicitly provision the
model before running offline. This engine uses multilingual E5 small only,
384-dimensional normalized vectors, mandatory query/passage prefixes and a
512-token hard ceiling. Titles in search representations use their first 32
tokens; citation text is unchanged. Adjacent sections are combined into roughly
384-token chunks with 48-token overlap, split at Markdown heading boundaries.
Identical adjacent subtitle cues share text but retain each locator span.
Raw numeric dump sections (at least 200 characters and over 65% digits) are
excluded from retrieval only. Short numeric examples and symbolic formulas are
retained. Snapshot and vault are untouched. The manifest records omitted section
and character counts; responses expose the omission as a coverage limitation.
Coverage checks account separately for indexed, empty and excluded sections.

`SearchEngine(config).search(query, limit=5)` combines FTS5 BM25 and normalized
dot-product ranks using reciprocal rank fusion (constant 60), reranked by
IDF-weighted query-term coverage and a penalty for isolated short headings. It returns one
chunk per source, up to 10 total. Unicode case folding, ё/е equivalence and
generic taxonomy topic aliases affect lexical representation only. Literal
quoted word tokens prevent FTS operator execution. Long Russian words use a
conservative two-letter suffix prefix match; this is an approximation, not a
linguistic stemmer. Multilingual dense retrieval supplies paraphrase support.

Each result contains source/chunk/revision identities, a bounded exact text
window, ordered `spans`, original file URLs, provenance, ranking scores, and the
current navigation lookup result. Span `start/end` are Python character offsets
in the immutable section; `text_start/text_end` refer to the returned window.
Generated separators are explicitly labelled. Unready, stale or edited cards
have a status without a usable URI. `get_fragment(config, chunk_id, generation,
revision)` verifies identities and returns the same bounded evidence format;
it never accepts a file path. Optional `offset=0` (CLI `--offset`) selects a
bounded window inside that chunk. Search focuses windows around query terms and
reports `excerpt_offset`, `excerpt_end`, and `continuation_offset`; reproduce a
search citation by passing its offset to get. It is not a document-download API.

Excerpts contain at most 1800 characters, with smaller windows for dense locator
metadata. Titles are capped at 240 characters and original URLs at 3 (URLs over
2000 characters are omitted, never falsified). `metadata_truncated`, `truncated`
and `continuation_chunk_id` expose these bounds. The complete JSON is at most
20000 characters; lower-ranked results are removed to fit. Chunk IDs identify
evidence for subsequent retrieval, not an unrestricted document capability.

Build/search/get require an observed OS network denial. The CLI enters the
offline process automatically (macOS sandbox or Linux seccomp on WSL 2). The
process checks the network restriction before processing. Offline HF settings and `local_files_only=True` additionally
disable downloads. Inference imports are lazy. Source text is never executed.

Artifacts are private SQLite FTS5 and float32 arrays. A single writer prepares
an isolated staging directory, checks vector shape/norm and section coverage,
fsyncs files, and atomically publishes only a complete derivative. Publication
coordinates with the ingestion writer lock. Reuse is by exact embedding-content
hash and pinned model/preprocessing identity. Generation, config, extractor,
model and chunking identities must match on every read and after search.
Failures leave the previous pointer intact; incomplete staging is unreadable.

`setup_needed`, `stale`, invalid query/limit, generation/revision mismatches and
missing fragment are explicit errors. Empty indexes return `no_results`;
semantic-only candidates or weighted query-term coverage below 0.45 return
`weak` with insufficient-evidence guidance. This conservative heuristic is not
a calibrated answerability probability.
`ok` means candidates exist, not that a complete answer is supported. Scores
are ranking measures, never confidence probabilities. Extraction warnings
remain visible and the retrieval engine makes no answer claims.

## Selected-source graph access

`related(config, source_id, limit=5)` and CLI/installed-runner `related SOURCE_ID
--limit N` accept an active canonical source ID, never a path. Limits are 1–10.
The result contains generation, graph status/revision, selected-source identity,
concept memberships, neighboring source cards and typed relation evidence.
Membership roles and relation kinds retain their separate meanings; a
`shared_concept` neighbor is thematic reading, not an asserted causal relation.

Ordinary reads hash-check the validated immutable artifact once, reuse its view
for selected note lookups and recheck generation/artifact after the operation.
They do not scan corpus sections or rerun full quotation validation. Source
lookup occurs outside the navigation lock. Current source/concept links require
matching generation, graph revision, renderer and actual note hash. Missing,
stale, invalid or edited notes expose status without a ready path/URI; original
evidence remains usable independently. An absent/stale graph returns empty
semantic lists and does not change search ranking or embedding identity.

All selected graph output fits 20000 serialized characters, including metadata.
Quotes are capped at 600 characters, evidence lists at two items and titles at
240 characters. Actual original URLs are retained up to three, omitting overlong
URLs instead of shortening them into invalid links. Low-priority neighbors,
relations and concepts are pruned to fit. `truncated` and `continuation` disclose
omission and direct callers to search/get for original context. Graph prose is
curatorial navigation, never a substitute for primary-source evidence.

Installed aggregate status separates graph freshness and review-state counts
from navigation and retrieval. Maintenance keeps refresh → export → search-build
ordering, reports note conflicts and allows stale semantic curation alongside
usable readable fallback/search. It never claims that refresh reviewed meaning.
Explicit enrichment is a separate authorized private workflow ending in exact
validation, import, guarded export and audit; no source content belongs in Git.
