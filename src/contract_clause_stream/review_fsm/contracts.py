from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from ..flagged_spans.contracts import QuarantineErrorCode


class FsmState(str, Enum):
    IDLE = "IDLE"
    IN_CLAUSE = "IN_CLAUSE"
    IN_RISK = "IN_RISK"
    RESYNCING = "RESYNCING"
    FINALIZED = "FINALIZED"


class FsmEventKind(str, Enum):
    CLAUSE_OPENED = "CLAUSE_OPENED"
    RISK_ANNOTATED = "RISK_ANNOTATED"
    CLAUSE_COMPLETED = "CLAUSE_COMPLETED"
    CLEAN_TEXT = "CLEAN_TEXT"
    ANOMALY_FLAGGED = "ANOMALY_FLAGGED"


@dataclass(frozen=True)
class RiskAnnotation:
    level: str
    category: str
    note: str
    text: str
    parent_clause_id: str | None
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    attributes: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "level": self.level,
            "category": self.category,
            "note": self.note,
            "text": self.text,
            "parent_clause_id": self.parent_clause_id,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class ClauseRecord:
    clause_uid: str
    docket_id: str
    clause_id: str
    clause_type: str
    parent_clause_id: str | None
    depth: int
    rulebook_version: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    body_char_start: int
    body_char_end: int
    text: str
    attributes: tuple[tuple[str, str], ...] = ()
    risk_annotations: tuple[RiskAnnotation, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "clause_uid": self.clause_uid,
            "docket_id": self.docket_id,
            "clause_id": self.clause_id,
            "clause_type": self.clause_type,
            "parent_clause_id": self.parent_clause_id,
            "depth": self.depth,
            "rulebook_version": self.rulebook_version,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "body_char_start": self.body_char_start,
            "body_char_end": self.body_char_end,
            "text": self.text,
            "attributes": dict(self.attributes),
            "risk_annotations": [r.to_dict() for r in self.risk_annotations],
        }


@dataclass(frozen=True)
class FsmAnomaly:
    error_code: QuarantineErrorCode
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    excerpt: str
    detail: dict[str, object] = field(default_factory=dict)
    has_matching_ancestor: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "error_code": self.error_code.value,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "excerpt": self.excerpt,
            "detail": dict(self.detail),
            "has_matching_ancestor": self.has_matching_ancestor,
        }


@dataclass(frozen=True)
class FsmEvent:
    kind: FsmEventKind
    rulebook_version: str
    clause: ClauseRecord | None = None
    risk: RiskAnnotation | None = None
    anomaly: FsmAnomaly | None = None
    text: str = ""
    char_start: int = 0
    char_end: int = 0
    byte_start: int = 0
    byte_end: int = 0


@dataclass(frozen=True)
class FsmSnapshot:
    docket_id: str
    rulebook_version: str
    state: FsmState
    open_clause_depth: int
    open_frame_count: int
    clauses_completed: int
    risks_annotated: int
    anomalies_flagged: int

    def to_dict(self) -> dict[str, object]:
        return {
            "docket_id": self.docket_id,
            "rulebook_version": self.rulebook_version,
            "state": self.state.value,
            "open_clause_depth": self.open_clause_depth,
            "open_frame_count": self.open_frame_count,
            "clauses_completed": self.clauses_completed,
            "risks_annotated": self.risks_annotated,
            "anomalies_flagged": self.anomalies_flagged,
        }
