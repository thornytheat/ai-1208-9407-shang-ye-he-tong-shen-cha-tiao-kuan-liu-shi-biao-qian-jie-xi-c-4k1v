from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json


class DocketStatus(str, Enum):
    OPEN = "OPEN"
    SEALED = "SEALED"
    RECALLED = "RECALLED"


class StorageError(Exception):
    """Base error for docket storage operations."""


class DocketNotFoundError(StorageError):
    """Raised when a docket id does not exist in storage."""


class RulebookNotFoundError(StorageError):
    """Raised when a rulebook version does not exist in storage."""


class RevisionConflictError(StorageError):
    """Raised when an optimistic concurrency revision check fails."""


class IdempotencyConflictError(StorageError):
    """Raised when re-committing a clause UID with conflicting payload content."""


@dataclass(frozen=True)
class RulebookPolicy:
    rulebook_version: str
    max_liability_cap_ratio: float = 1.0
    cap_conflict_tolerance: float = 0.05
    allow_uncapped_indemnity: bool = False
    allow_consequential_waiver_clash: bool = False
    max_nesting_depth: int = 4
    early_emit_types: tuple[str, ...] = (
        "definition",
        "notice",
        "governing_law",
        "recital",
        "schedule",
    )
    active: bool = True

    def validate(self) -> None:
        if not self.rulebook_version or not self.rulebook_version.strip():
            raise ValueError("rulebook_version must be non-empty")
        if self.max_liability_cap_ratio <= 0.0:
            raise ValueError("max_liability_cap_ratio must be positive")
        if self.cap_conflict_tolerance < 0.0:
            raise ValueError("cap_conflict_tolerance must be non-negative")
        if self.max_nesting_depth <= 0:
            raise ValueError("max_nesting_depth must be positive")

    def to_dict(self) -> dict[str, object]:
        return {
            "rulebook_version": self.rulebook_version,
            "max_liability_cap_ratio": self.max_liability_cap_ratio,
            "cap_conflict_tolerance": self.cap_conflict_tolerance,
            "allow_uncapped_indemnity": self.allow_uncapped_indemnity,
            "allow_consequential_waiver_clash": self.allow_consequential_waiver_clash,
            "max_nesting_depth": self.max_nesting_depth,
            "early_emit_types": list(self.early_emit_types),
            "active": self.active,
        }


@dataclass(frozen=True)
class DocketHeader:
    docket_id: str
    contract_title: str
    counterparty: str
    rulebook_version: str
    revision: int
    status: DocketStatus
    last_byte_offset: int
    last_char_offset: int
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "docket_id": self.docket_id,
            "contract_title": self.contract_title,
            "counterparty": self.counterparty,
            "rulebook_version": self.rulebook_version,
            "revision": self.revision,
            "status": self.status.value,
            "last_byte_offset": self.last_byte_offset,
            "last_char_offset": self.last_char_offset,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CommittedClause:
    clause_uid: str
    docket_id: str
    clause_id: str
    clause_type: str
    parent_clause_id: str | None
    rulebook_version: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    decision: str
    cap_ratio: float | None
    uncapped_indemnity: bool
    excludes_consequential: bool
    includes_consequential: bool
    text: str
    risk_annotations: tuple[dict[str, object], ...] = ()
    quarantined: bool = False
    cap_scopes: tuple[str, ...] = ()
    tier_ratios: tuple[float, ...] = ()
    is_tiered: bool = False
    superseded_by: str | None = None
    supersedes_clause_id: str | None = None

    def payload_digest(self) -> str:
        canonical = json.dumps(
            {
                "clause_id": self.clause_id,
                "clause_type": self.clause_type,
                "parent_clause_id": self.parent_clause_id,
                "char_start": self.char_start,
                "char_end": self.char_end,
                "byte_start": self.byte_start,
                "byte_end": self.byte_end,
                "text": self.text,
                "cap_scopes": list(self.cap_scopes),
                "tier_ratios": list(self.tier_ratios),
                "is_tiered": self.is_tiered,
                "supersedes_clause_id": self.supersedes_clause_id,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            "clause_uid": self.clause_uid,
            "docket_id": self.docket_id,
            "clause_id": self.clause_id,
            "clause_type": self.clause_type,
            "parent_clause_id": self.parent_clause_id,
            "rulebook_version": self.rulebook_version,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "decision": self.decision,
            "cap_ratio": self.cap_ratio,
            "uncapped_indemnity": self.uncapped_indemnity,
            "excludes_consequential": self.excludes_consequential,
            "includes_consequential": self.includes_consequential,
            "text": self.text,
            "risk_annotations": list(self.risk_annotations),
            "quarantined": self.quarantined,
            "cap_scopes": list(self.cap_scopes),
            "tier_ratios": list(self.tier_ratios),
            "is_tiered": self.is_tiered,
            "superseded_by": self.superseded_by,
            "supersedes_clause_id": self.supersedes_clause_id,
        }


@dataclass(frozen=True)
class QuarantineEntry:
    record_id: str
    docket_id: str
    error_code: str
    rulebook_version: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    excerpt: str
    detail: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "docket_id": self.docket_id,
            "error_code": self.error_code,
            "rulebook_version": self.rulebook_version,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "excerpt": self.excerpt,
            "detail": dict(self.detail),
        }
