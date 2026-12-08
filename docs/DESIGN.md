# Architecture & Design

## System Overview

`contract_clause_stream` is a deterministic streaming parser and policy arbitration engine for bilingual (Chinese/English) commercial procurement and M&A contract reviews. Input arrives as arbitrary UTF-8 byte fragments from upstream LLM review pipelines or document scanners. Output consists of span-accurate structured clause records stored in SQLite WAL and structured quarantine records for conflicting or malformed segments.

## Layered Dependency Graph (Acyclic DAG)

```
clause_intake       span_stitcher       docket_store
                          |                |     |
                    markup_lexer    flagged_spans |
                          |            |         |
                          +-----+------+---------+
                                |
                            review_fsm
                                |
                         liability_clash
                                |
                           fuzz_runner
```

All cross-module dependencies flow strictly downward through public `contracts` and `service` interfaces. Top-level `runtime.py` coordinates live docket pipelines, `cli.py` exposes command-line workflows, and `server.py` wraps `runtime.py` behind `http.server.ThreadingHTTPServer`.

## Key Design Decisions

### 1. Exact Dual-Coordinate Span Tracking (`span_stitcher` + `markup_lexer`)

Upstream LLM tokenizers emit UTF-8 byte chunks that frequently split 3-byte CJK characters, 4-byte symbols, or multi-character tag delimiters (`[[`, `]]`, `\[\[`). `span_stitcher` uses an incremental byte state buffer rather than `bytes.decode(errors="ignore")` on individual chunks, retaining incomplete UTF-8 lead/continuation bytes until completed and emitting per-codepoint byte widths. `markup_lexer` operates on `(char, char_offset, byte_offset, byte_len)` tuples so every token records exact `[char_start, char_end)` and `[byte_start, byte_end)` slices matching the original document.

### 2. Bounded Memory & Backpressure (`clause_intake` + `markup_lexer`)

Each session maintains a bounded byte queue (`max_buffer_bytes`) with hysteresis watermarks (`high_watermark_ratio`, `low_watermark_ratio`). Inside the lexer, any unclosed `[[` tag that exceeds `max_tag_chars` is aborted with `UNCLOSED_TAG_OVERFLOW` and resynchronized cleanly, ensuring linear memory bounds even under adversarial streams.

### 3. Early Emission vs. Liability Clash Buffering (`review_fsm` + `liability_clash`)

Informational clauses (`definition`, `notice`, `governing_law`, `recital`, `schedule`) without liability cues or high-risk markers are eligible for early emission upon completion. Liability-bearing clauses (`indemnity`, `liability_cap`, `warranty`, `liquidated_damages`, or prose matching liability/indemnity patterns) are evaluated against both the active rulebook ceiling and previously committed clauses on the same docket to catch:

- Unlimited indemnity paired with an aggregate liability cap.
- Conflicting numeric liability-cap ratios across clauses.
- Simultaneous exclusion and inclusion of consequential/indirect damages.
- Cap ratios exceeding the active rulebook ceiling.

### 4. Version Propagation & Persistence (`docket_store` -> `review_fsm` -> `liability_clash` -> `flagged_spans`)

`docket_store` persists versioned legal rulebooks in SQLite WAL mode with optimistic concurrency (`revision` integer checks) and idempotent clause commits (`clause_uid` + payload digest verification). Both `review_fsm` and `liability_clash` bind to the docket's `RulebookPolicy`. When a newer rulebook is activated or a contract docket is recalled, version drift propagates through `liability_clash` and `flagged_spans` into `docket_store`, isolating stale-version clauses rather than silently committing them under mixed policies.
