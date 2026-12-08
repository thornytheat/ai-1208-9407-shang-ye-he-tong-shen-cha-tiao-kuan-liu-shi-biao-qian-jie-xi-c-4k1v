from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ..docket_store.contracts import CommittedClause
from ..flagged_spans.contracts import QuarantineErrorCode


class ArbitrationAction(str, Enum):
    EARLY_EMIT = "EARLY_EMIT"
    COMMIT_CLEAN = "COMMIT_CLEAN"
    QUARANTINE_CLASH = "QUARANTINE_CLASH"
    QUARANTINE_STALE = "QUARANTINE_STALE"


class BufferPolicy(str, Enum):
    EARLY_EMIT_ELIGIBLE = "EARLY_EMIT_ELIGIBLE"
    HOLD_UNTIL_CLAUSE_END = "HOLD_UNTIL_CLAUSE_END"


class ClashKind(str, Enum):
    UNCAPPED_POLICY_BREACH = "UNCAPPED_POLICY_BREACH"
    CAP_CEILING_EXCEEDED = "CAP_CEILING_EXCEEDED"
    UNCAPPED_VS_CAPPED_CLASH = "UNCAPPED_VS_CAPPED_CLASH"
    CAP_RATIO_CONTRADICTION = "CAP_RATIO_CONTRADICTION"
    CONSEQUENTIAL_DAMAGES_CLASH = "CONSEQUENTIAL_DAMAGES_CLASH"
    SELF_CONTRADICTORY_CLAUSE = "SELF_CONTRADICTORY_CLAUSE"
    STALE_RULEBOOK_VERSION = "STALE_RULEBOOK_VERSION"
    TIER_CAP_CEILING_EXCEEDED = "TIER_CAP_CEILING_EXCEEDED"
    CAP_SCOPE_DISTINCT_NO_CONFLICT = "CAP_SCOPE_DISTINCT_NO_CONFLICT"
    CLAUSE_SUPERSEDED = "CLAUSE_SUPERSEDED"


@dataclass(frozen=True)
class LiabilityProfile:
    is_liability_bearing: bool
    cap_ratio: float | None
    uncapped_indemnity: bool
    excludes_consequential: bool
    includes_consequential: bool
    high_risk_count: int
    matched_cues: tuple[str, ...] = ()
    cap_scopes: tuple[str, ...] = ()
    tier_ratios: tuple[float, ...] = ()
    is_tiered: bool = False
    cap_analysis: object | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "is_liability_bearing": self.is_liability_bearing,
            "cap_ratio": self.cap_ratio,
            "uncapped_indemnity": self.uncapped_indemnity,
            "excludes_consequential": self.excludes_consequential,
            "includes_consequential": self.includes_consequential,
            "high_risk_count": self.high_risk_count,
            "matched_cues": list(self.matched_cues),
            "cap_scopes": list(self.cap_scopes),
            "tier_ratios": list(self.tier_ratios),
            "is_tiered": self.is_tiered,
        }
        if self.cap_analysis is not None and hasattr(self.cap_analysis, "to_dict"):
            payload["cap_analysis"] = self.cap_analysis.to_dict()
        return payload


@dataclass(frozen=True)
class ClashEvidence:
    clash_kind: ClashKind
    summary: str
    conflicting_clause_id: str | None = None
    conflicting_char_start: int | None = None
    conflicting_char_end: int | None = None
    expected_rulebook_version: str | None = None
    observed_cap_ratio: float | None = None
    reference_cap_ratio: float | None = None
    scope_label: str | None = None
    sentence_text: str | None = None
    sentence_char_start: int | None = None
    sentence_char_end: int | None = None
    sentence_byte_start: int | None = None
    sentence_byte_end: int | None = None
    tier_label: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "clash_kind": self.clash_kind.value,
            "summary": self.summary,
            "conflicting_clause_id": self.conflicting_clause_id,
            "conflicting_char_start": self.conflicting_char_start,
            "conflicting_char_end": self.conflicting_char_end,
            "expected_rulebook_version": self.expected_rulebook_version,
            "observed_cap_ratio": self.observed_cap_ratio,
            "reference_cap_ratio": self.reference_cap_ratio,
            "scope_label": self.scope_label,
            "sentence_text": self.sentence_text,
            "sentence_char_start": self.sentence_char_start,
            "sentence_char_end": self.sentence_char_end,
            "sentence_byte_start": self.sentence_byte_start,
            "sentence_byte_end": self.sentence_byte_end,
            "tier_label": self.tier_label,
        }


@dataclass(frozen=True)
class ArbitrationDecision:
    action: ArbitrationAction
    clause: CommittedClause
    profile: LiabilityProfile
    evidences: tuple[ClashEvidence, ...] = ()
    quarantine_code: QuarantineErrorCode | None = None

    @property
    def is_quarantined(self) -> bool:
        return self.action in (
            ArbitrationAction.QUARANTINE_CLASH,
            ArbitrationAction.QUARANTINE_STALE,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action.value,
            "clause_uid": self.clause.clause_uid,
            "clause_id": self.clause.clause_id,
            "rulebook_version": self.clause.rulebook_version,
            "quarantine_code": self.quarantine_code.value if self.quarantine_code else None,
            "profile": self.profile.to_dict(),
            "evidences": [item.to_dict() for item in self.evidences],
        }
