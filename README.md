> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# contract-clause-stream

Streaming commercial contract clause markup parser and conflicting liability sentence isolator written in pure Python 3.11 standard library.

## Scope

`contract_clause_stream` processes incremental UTF-8 byte streams of commercial procurement and M&A agreements containing Markdown prose and inline review markup:

- `[[CLAUSE id="..." type="..."]]...[[/CLAUSE]]`
- `[[RISK level="..." category="..."]]...[[/RISK]]`
- Escaped literal brackets (`\[\[` and `\]\]`) and quoted attributes containing `]]`

Every emitted clause, risk annotation, and quarantined anomaly preserves exact Unicode character offsets (`char_start`, `char_end`) and raw UTF-8 byte offsets (`byte_start`, `byte_end`) regardless of how the byte stream is chunked (1-byte, arbitrary splits, or single buffer).

## Architecture

The package is organized into isolated sub-packages under `src/contract_clause_stream/`:

1. `clause_intake` — Multi-contract stream session manager with bounded byte buffers, watermark backpressure metering, and idempotency-key shard retry deduplication.
2. `span_stitcher` — Incremental UTF-8 and BOM decoder tracking cumulative byte and character offsets across split multi-byte characters.
3. `markup_lexer` — Streaming character-level tokenizer for clause/risk tags, escaped brackets, and quoted attributes.
4. `review_fsm` — Nested clause review state machine tracking parent/child frames, nesting depth limits, and EOF truncation handling.
5. `liability_clash` — Policy arbiter deciding early emission of clean informational clauses vs. full-clause buffering to detect mutually conflicting indemnity/liability-cap sentences.
6. `liability_clash.cap_policy` — Pure scope-aware cap extraction: tiered liquidated-damages rungs, normalized scope labels (so differently-scoped caps never falsely conflict), and sentence-level evidence spans.
7. `supersession` — Late supplemental-agreement detection and prior-clause replacement that retires old rows and purges lapsed quarantine conclusions.
8. `flagged_spans` — Quarantine and resync ledger isolating unclosed tags, tag mismatches, liability clashes, and stale-rulebook clauses.
9. `docket_store` — SQLite WAL persistence storing rulebook versions, optimistic-lock docket revisions, idempotent clause commits, supersession state, and checkpoints.
10. `fuzz_runner` — Chunk-split equivalence verifier, adversarial markup fuzzer, and latency/memory benchmarker.

## Quick Start

```bash
# Run unit tests (Python 3.11 stdlib only)
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# Run end-to-end demo workflow
PYTHONPATH=src python3 -m contract_clause_stream.cli demo

# Run latency and memory benchmark
PYTHONPATH=src python3 -m contract_clause_stream.cli bench --items 1500

# Run chunk-split equivalence and adversarial markup fuzzer
PYTHONPATH=src python3 -m contract_clause_stream.cli fuzz --cases 24

# Launch HTTP API server
PYTHONPATH=src python3 -m contract_clause_stream.cli serve --host 0.0.0.0 --port 8000
```

## Container Deployment

```bash
docker compose up -d --build
curl -fsS http://127.0.0.1:18306/healthz
curl -fsS http://127.0.0.1:18306/routes
```

## HTTP API Endpoints

- `GET /healthz` — Service liveness and active rulebook summary.
- `GET /routes` — Machine-readable endpoint directory.
- `POST /api/v1/dockets` — Create a contract review docket bound to a rulebook version.
- `POST /api/v1/dockets/<id>/feed` — Feed an incremental stream chunk (with optional `eof` flag and `idempotency_key`; concurrent retries of the same shard are deduplicated and never double-commit or double-alert).
- `GET /api/v1/dockets/<id>/clauses` — Retrieve docket state, committed clauses, superseded clauses, and quarantined spans.
- `POST /api/v1/rulebooks` — Register and activate a new rulebook version with optional stale-clause quarantine sweep.
- `POST /api/v1/dockets/<id>/recall` — Recall an active docket and quarantine its clauses.
