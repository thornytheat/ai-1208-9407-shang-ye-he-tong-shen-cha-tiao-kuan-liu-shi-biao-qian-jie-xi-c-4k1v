# Technical Specification

## Markup Grammar

Commercial contract review streams interleave standard UTF-8 Markdown prose with inline double-bracket annotations:

- Clause open tag: `[[CLAUSE attr="value" ...]]`
- Clause close tag: `[[/CLAUSE]]`
- Risk open tag: `[[RISK attr="value" ...]]`
- Risk close tag: `[[/RISK]]`
- Escaped literal brackets: `\[\[` emits literal `[[`, `\]\]` emits literal `]]` without triggering tag parsing.

### Attribute Rules

- Keys match `[A-Za-z_][A-Za-z0-9_-]*` and are normalized to lowercase.
- Values may be double-quoted (`"..."`), single-quoted (`'...'`), or unquoted tokens without whitespace or `]`.
- Quoted values support backslash escapes (`\"`, `\'`, `\\`) and may legally contain `]]` without terminating the enclosing tag.
- Duplicate keys or malformed attribute syntax produce a structured `INVALID_ATTRIBUTE` quarantine entry.

## Offset & Coordinate Contract

- `byte_start`, `byte_end`: 0-based half-open offsets in the raw input byte stream (including a leading UTF-8 BOM if present, which advances `byte_offset` by 3 and `char_offset` by 0).
- `char_start`, `char_end`: 0-based half-open offsets in the decoded Unicode character stream (excluding BOM).
- Invariant: Feeding a document as a single buffer, 1 byte at a time, or via arbitrary random chunk cuts MUST yield identical token streams, clause spans, arbitration decisions, and quarantine records.

## Quarantine Error Codes

| Error Code | Trigger Condition |
| --- | --- |
| `MALFORMED_UTF8` | Invalid UTF-8 lead/continuation byte or truncated sequence at EOF |
| `UNCLOSED_TAG` | Tag opened with `[[` terminated by EOF without closing `]]` |
| `UNCLOSED_TAG_OVERFLOW` | Unclosed tag exceeds `max_tag_chars` buffer bound |
| `INVALID_ATTRIBUTE` | Malformed tag header or attribute syntax |
| `TAG_MISMATCH` | Closing tag does not match top open frame or appears without open frame |
| `DEPTH_EXCEEDED` | Nested `[[CLAUSE]]` depth exceeds `rulebook.max_nesting_depth` |
| `EOF_TRUNCATED_CLAUSE` | Stream reaches EOF while one or more clause/risk frames remain unclosed |
| `LIABILITY_CLASH` | Mutually conflicting indemnity, cap ratio, or consequential-damages terms |
| `TIER_CAP_CEILING_EXCEEDED` | A rung of a tiered liquidated-damages ladder exceeds the active rulebook ceiling |
| `STALE_RULEBOOK` | Clause evaluated against a superseded rulebook version |
| `DOCKET_RECALLED` | Contract docket recalled; active/new clauses isolated |

### Scope & Tiered-Damages Contract

- Cap mentions carry a normalized `scope_label`. A `CAP_RATIO_CONTRADICTION` is only emitted when two mentions share the same scope; caps governing different subject scopes (e.g. aggregate vs. tax claims, delivery delay vs. quality defects) never conflict.
- A clause may declare an explicit scope via the `scope="..."` open-tag attribute, which overrides the prose heuristic.
- Tiered liquidated-damages clauses expose one `CapMention` per rung (`tier_label`, ratio, and sentence spans). The rulebook ceiling is enforced against every rung.
- Every cap-related `ClashEvidence` includes `sentence_text` plus document-level `sentence_char_start/end` and `sentence_byte_start/end` so the dispute can be located in the original sentence.

### Supplemental-Agreement Supersession Contract

- A clause is treated as a supplemental replacement when it carries a `supersedes`/`replaces` attribute, a replacement verb naming a target clause id, or recognized bilingual supplemental-agreement prose. Without an explicit target, replacement resolves by identical `clause_id`.
- Superseded prior clauses are moved to a separate `superseded_clauses` ledger (decision `SUPERSEDED`, excluded from both clean and quarantined active views), removed from clash arbitration state, and their previously generated quarantine records are deleted so no lapsed conclusion remains visible.

### Shard Idempotency Contract

- `POST /api/v1/dockets/<id>/feed` accepts an optional `idempotency_key`. When omitted, the pipeline derives a deterministic key from `docket_id`, the `eof` flag, and the SHA-256 of the chunk bytes.
- A repeated key for the same docket is acknowledged as `duplicate_chunk: true` without re-parsing, re-committing clauses, re-emitting quarantine records, or advancing the docket `revision`. This makes concurrent retries of the same shard safe under the threaded HTTP server.

## Storage & Concurrency Contract

SQLite WAL database stored under `APP_DATA_DIR` (or explicit `--data-dir`):

- `rulebooks`: Versioned legal review policies (`rulebook_version` primary key, single active version).
- `dockets`: Contract review headers with `revision` optimistic lock counter and byte/char checkpoints.
- `clauses`: Committed clause records keyed by deterministic `clause_uid` with SHA-256 payload digest for idempotent retries.
- `quarantine_records`: Isolated anomalies linked to `docket_id`, `rulebook_version`, and exact offsets.

## CLI & HTTP Interface

### CLI Subcommands

- `python3 -m contract_clause_stream.cli demo` — Executes the fixture workload including chunked streaming, clash detection, rulebook upgrade, and stale-clause isolation; prints JSON.
- `python3 -m contract_clause_stream.cli bench [--items N] [--chunks M]` — Benchmarks throughput, P50/P95 chunk latency, and `tracemalloc` peak memory; prints JSON.
- `python3 -m contract_clause_stream.cli fuzz [--cases N] [--seed S]` — Runs 1-byte / random-cut / whole-buffer equivalence tests and adversarial malformed markup fuzzing; prints JSON.
- `python3 -m contract_clause_stream.cli serve [--host H] [--port P]` — Starts the threaded HTTP API server.

### HTTP Endpoints

- `GET /healthz` -> `200 OK` with `{"status": "ok", "active_rulebook": ...}`
- `GET /routes` -> `200 OK` listing all supported routes and methods
- `POST /api/v1/dockets` -> `201 Created` with docket header and revision
- `POST /api/v1/dockets/<id>/feed` -> `200 OK` with chunk processing telemetry, newly committed clauses, and flagged spans
- `GET /api/v1/dockets/<id>/clauses` -> `200 OK` with docket metadata, clauses, and quarantine records
- `POST /api/v1/rulebooks` -> `201 Created` activating a new rulebook version and returning stale-clause isolation count
- `POST /api/v1/dockets/<id>/recall` -> `200 OK` recalling the docket and quarantining clauses
