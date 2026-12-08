from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CanonicalStreamOutcome:
    strategy: str
    chunk_count: int
    total_bytes: int
    total_chars: int
    token_signature: tuple[tuple[object, ...], ...]
    clause_signature: tuple[tuple[object, ...], ...]
    decision_signature: tuple[tuple[object, ...], ...]
    quarantine_signature: tuple[tuple[object, ...], ...]

    def matches(self, other: CanonicalStreamOutcome) -> bool:
        return (
            self.total_bytes == other.total_bytes
            and self.total_chars == other.total_chars
            and self.token_signature == other.token_signature
            and self.clause_signature == other.clause_signature
            and self.decision_signature == other.decision_signature
            and self.quarantine_signature == other.quarantine_signature
        )


@dataclass(frozen=True)
class EquivalenceReport:
    payload_bytes: int
    strategies_tested: tuple[str, ...]
    all_equivalent: bool
    clause_count: int
    quarantine_count: int
    mismatches: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "payload_bytes": self.payload_bytes,
            "strategies_tested": list(self.strategies_tested),
            "all_equivalent": self.all_equivalent,
            "clause_count": self.clause_count,
            "quarantine_count": self.quarantine_count,
            "mismatches": list(self.mismatches),
        }


@dataclass(frozen=True)
class FuzzCaseResult:
    case_name: str
    payload_bytes: int
    equivalent: bool
    clause_count: int
    quarantine_codes: tuple[str, ...]
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "case_name": self.case_name,
            "payload_bytes": self.payload_bytes,
            "equivalent": self.equivalent,
            "clause_count": self.clause_count,
            "quarantine_codes": list(self.quarantine_codes),
            "error": self.error,
        }


@dataclass(frozen=True)
class FuzzSuiteReport:
    seed: int
    cases_run: int
    all_equivalent: bool
    unhandled_exceptions: int
    total_clauses_parsed: int
    total_quarantined: int
    error_code_counts: dict[str, int] = field(default_factory=dict)
    case_results: tuple[FuzzCaseResult, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "seed": self.seed,
            "cases_run": self.cases_run,
            "all_equivalent": self.all_equivalent,
            "unhandled_exceptions": self.unhandled_exceptions,
            "total_clauses_parsed": self.total_clauses_parsed,
            "total_quarantined": self.total_quarantined,
            "error_code_counts": dict(self.error_code_counts),
            "case_results": [item.to_dict() for item in self.case_results],
        }


@dataclass(frozen=True)
class BenchmarkReport:
    items: int
    chunk_size: int
    total_bytes: int
    total_chars: int
    chunks_processed: int
    clauses_processed: int
    early_emitted: int
    clean_committed: int
    quarantined_clashes: int
    elapsed_ms: float
    chunks_per_sec: float
    clauses_per_sec: float
    p50_chunk_us: float
    p95_chunk_us: float
    current_memory_bytes: int
    peak_memory_bytes: int
    bytes_per_clause_overhead: float

    def to_dict(self) -> dict[str, object]:
        return {
            "items": self.items,
            "chunk_size": self.chunk_size,
            "total_bytes": self.total_bytes,
            "total_chars": self.total_chars,
            "chunks_processed": self.chunks_processed,
            "clauses_processed": self.clauses_processed,
            "early_emitted": self.early_emitted,
            "clean_committed": self.clean_committed,
            "quarantined_clashes": self.quarantined_clashes,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "chunks_per_sec": round(self.chunks_per_sec, 2),
            "clauses_per_sec": round(self.clauses_per_sec, 2),
            "p50_chunk_us": round(self.p50_chunk_us, 3),
            "p95_chunk_us": round(self.p95_chunk_us, 3),
            "current_memory_bytes": self.current_memory_bytes,
            "peak_memory_bytes": self.peak_memory_bytes,
            "bytes_per_clause_overhead": round(self.bytes_per_clause_overhead, 2),
        }
