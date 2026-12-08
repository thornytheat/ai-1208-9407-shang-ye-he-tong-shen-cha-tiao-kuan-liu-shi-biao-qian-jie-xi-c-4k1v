from __future__ import annotations

from collections import deque
import threading

from ..docket_store.contracts import CommittedClause
from .contracts import (
    FlaggedSpanRecord,
    QuarantineConfig,
    QuarantineErrorCode,
    QuarantineSeverity,
    ResyncAction,
    ResyncDirective,
)

_RESYNC_TABLE: dict[QuarantineErrorCode, tuple[ResyncAction, QuarantineSeverity, bool, str]] = {
    QuarantineErrorCode.MALFORMED_UTF8: (
        ResyncAction.CONTINUE,
        QuarantineSeverity.MEDIUM,
        False,
        "replace malformed byte span and keep exact offsets",
    ),
    QuarantineErrorCode.UNCLOSED_TAG: (
        ResyncAction.FLUSH_OPEN_FRAMES,
        QuarantineSeverity.HIGH,
        True,
        "isolate unclosed tag at EOF and flush active frames",
    ),
    QuarantineErrorCode.UNCLOSED_TAG_OVERFLOW: (
        ResyncAction.CONTINUE,
        QuarantineSeverity.HIGH,
        False,
        "abort oversized tag buffer and resync in prose state",
    ),
    QuarantineErrorCode.INVALID_ATTRIBUTE: (
        ResyncAction.CONTINUE,
        QuarantineSeverity.MEDIUM,
        False,
        "skip malformed tag header and continue parsing prose",
    ),
    QuarantineErrorCode.TAG_MISMATCH: (
        ResyncAction.DISCARD_UNEXPECTED_CLOSE,
        QuarantineSeverity.HIGH,
        False,
        "isolate mismatched close tag without corrupting outer clause",
    ),
    QuarantineErrorCode.DEPTH_EXCEEDED: (
        ResyncAction.DROP_EXCESS_NESTING,
        QuarantineSeverity.HIGH,
        True,
        "ignore over-nested clause open tag beyond rulebook limit",
    ),
    QuarantineErrorCode.EOF_TRUNCATED_CLAUSE: (
        ResyncAction.FLUSH_OPEN_FRAMES,
        QuarantineSeverity.HIGH,
        True,
        "quarantine unclosed clause frame when stream hits EOF",
    ),
    QuarantineErrorCode.LIABILITY_CLASH: (
        ResyncAction.CONTINUE,
        QuarantineSeverity.CRITICAL,
        True,
        "isolate conflicting indemnity or liability-cap sentence",
    ),
    QuarantineErrorCode.STALE_RULEBOOK: (
        ResyncAction.CONTINUE,
        QuarantineSeverity.HIGH,
        True,
        "isolate clause bound to superseded rulebook version",
    ),
    QuarantineErrorCode.DOCKET_RECALLED: (
        ResyncAction.HALT_DOCKET,
        QuarantineSeverity.CRITICAL,
        True,
        "halt docket processing and isolate all recalled clauses",
    ),
}


class FlaggedSpanIsolator:
    """Quarantine ledger and deterministic resync coordinator for flagged contract spans."""

    def __init__(self, config: QuarantineConfig | None = None) -> None:
        self._config = config or QuarantineConfig()
        self._config.validate()
        self._lock = threading.RLock()
        self._records: dict[str, deque[FlaggedSpanRecord]] = {}
        self._seen_ids: dict[str, set[str]] = {}
        self._overflow_dropped: dict[str, int] = {}

    @property
    def config(self) -> QuarantineConfig:
        return self._config

    def compute_resync_action(
        self,
        error_code: QuarantineErrorCode,
        *,
        has_matching_ancestor: bool = False,
    ) -> ResyncDirective:
        action, severity, drop_clause, reason = _RESYNC_TABLE[error_code]
        if error_code == QuarantineErrorCode.TAG_MISMATCH and has_matching_ancestor:
            action = ResyncAction.POP_MISMATCHED_FRAME
            reason = "unwind unclosed inner frame to resynchronize with matching ancestor"
        return ResyncDirective(
            error_code=error_code,
            action=action,
            severity=severity,
            should_drop_current_clause=drop_clause,
            reason=reason,
        )

    def isolate(
        self,
        *,
        docket_id: str,
        error_code: QuarantineErrorCode,
        rulebook_version: str,
        char_start: int,
        char_end: int,
        byte_start: int,
        byte_end: int,
        excerpt: str,
        detail: dict[str, object] | None = None,
        has_matching_ancestor: bool = False,
    ) -> tuple[FlaggedSpanRecord, bool]:
        directive = self.compute_resync_action(
            error_code,
            has_matching_ancestor=has_matching_ancestor,
        )
        clipped = self._clip_excerpt(excerpt)
        record_id = FlaggedSpanRecord.build_id(
            docket_id=docket_id,
            error_code=error_code,
            char_start=char_start,
            char_end=char_end,
            byte_start=byte_start,
            rulebook_version=rulebook_version,
        )
        record = FlaggedSpanRecord(
            record_id=record_id,
            docket_id=docket_id,
            error_code=error_code,
            severity=directive.severity,
            rulebook_version=rulebook_version,
            char_start=char_start,
            char_end=char_end,
            byte_start=byte_start,
            byte_end=byte_end,
            excerpt=clipped,
            resync_action=directive.action,
            detail=dict(detail or {}),
        )
        return self.add_record(record)

    def add_record(self, record: FlaggedSpanRecord) -> tuple[FlaggedSpanRecord, bool]:
        with self._lock:
            seen = self._seen_ids.setdefault(record.docket_id, set())
            if record.record_id in seen:
                return record, False
            bucket = self._records.setdefault(record.docket_id, deque())
            if len(bucket) >= self._config.max_records_per_docket:
                evicted = bucket.popleft()
                seen.discard(evicted.record_id)
                self._overflow_dropped[record.docket_id] = (
                    self._overflow_dropped.get(record.docket_id, 0) + 1
                )
            bucket.append(record)
            seen.add(record.record_id)
            return record, True

    def isolate_stale_clauses(
        self,
        clauses: list[CommittedClause],
        *,
        active_rulebook_version: str,
        reason: str = "rulebook_upgrade",
    ) -> list[FlaggedSpanRecord]:
        created: list[FlaggedSpanRecord] = []
        for clause in clauses:
            if clause.rulebook_version == active_rulebook_version:
                continue
            rec, is_new = self.isolate(
                docket_id=clause.docket_id,
                error_code=QuarantineErrorCode.STALE_RULEBOOK,
                rulebook_version=clause.rulebook_version,
                char_start=clause.char_start,
                char_end=clause.char_end,
                byte_start=clause.byte_start,
                byte_end=clause.byte_end,
                excerpt=clause.text,
                detail={
                    "clause_uid": clause.clause_uid,
                    "clause_id": clause.clause_id,
                    "stale_version": clause.rulebook_version,
                    "active_version": active_rulebook_version,
                    "reason": reason,
                },
            )
            if is_new:
                created.append(rec)
        return created

    def isolate_recalled_clauses(
        self,
        docket_id: str,
        clauses: list[CommittedClause],
        *,
        rulebook_version: str,
        reason: str = "contract_recalled",
    ) -> list[FlaggedSpanRecord]:
        created: list[FlaggedSpanRecord] = []
        for clause in clauses:
            rec, is_new = self.isolate(
                docket_id=docket_id,
                error_code=QuarantineErrorCode.DOCKET_RECALLED,
                rulebook_version=rulebook_version,
                char_start=clause.char_start,
                char_end=clause.char_end,
                byte_start=clause.byte_start,
                byte_end=clause.byte_end,
                excerpt=clause.text,
                detail={
                    "clause_uid": clause.clause_uid,
                    "clause_id": clause.clause_id,
                    "reason": reason,
                },
            )
            if is_new:
                created.append(rec)
        return created

    def list_records(self, docket_id: str) -> list[FlaggedSpanRecord]:
        with self._lock:
            return sorted(
                self._records.get(docket_id, ()),
                key=lambda r: (r.char_start, r.byte_start, r.error_code.value, r.record_id),
            )

    def remove_records(self, docket_id: str, record_ids: list[str]) -> int:
        """Drop quarantine conclusions that have lapsed (e.g. after supersession)."""
        if not record_ids:
            return 0
        wanted = set(record_ids)
        with self._lock:
            bucket = self._records.get(docket_id)
            if not bucket:
                return 0
            before = len(bucket)
            survivors = deque(item for item in bucket if item.record_id not in wanted)
            removed = before - len(survivors)
            if removed:
                self._records[docket_id] = survivors
                seen = self._seen_ids.get(docket_id)
                if seen is not None:
                    seen.difference_update(wanted)
            return removed

    def stats(self, docket_id: str) -> dict[str, object]:
        with self._lock:
            records = list(self._records.get(docket_id, ()))
            by_code: dict[str, int] = {}
            by_severity: dict[str, int] = {}
            for rec in records:
                by_code[rec.error_code.value] = by_code.get(rec.error_code.value, 0) + 1
                by_severity[rec.severity.value] = by_severity.get(rec.severity.value, 0) + 1
            return {
                "docket_id": docket_id,
                "count": len(records),
                "overflow_dropped": self._overflow_dropped.get(docket_id, 0),
                "by_error_code": by_code,
                "by_severity": by_severity,
            }

    def _clip_excerpt(self, text: str) -> str:
        compact = " ".join(text.split())
        if len(compact) <= self._config.excerpt_max_chars:
            return compact
        return compact[: self._config.excerpt_max_chars - 3] + "..."
