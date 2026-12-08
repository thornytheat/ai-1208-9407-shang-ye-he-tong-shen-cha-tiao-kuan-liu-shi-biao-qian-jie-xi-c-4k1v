from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import hashlib

from ..docket_store.contracts import QuarantineEntry


class QuarantineErrorCode(str, Enum):
    MALFORMED_UTF8 = "MALFORMED_UTF8"
    UNCLOSED_TAG = "UNCLOSED_TAG"
    UNCLOSED_TAG_OVERFLOW = "UNCLOSED_TAG_OVERFLOW"
    INVALID_ATTRIBUTE = "INVALID_ATTRIBUTE"
    TAG_MISMATCH = "TAG_MISMATCH"
    DEPTH_EXCEEDED = "DEPTH_EXCEEDED"
    EOF_TRUNCATED_CLAUSE = "EOF_TRUNCATED_CLAUSE"
    LIABILITY_CLASH = "LIABILITY_CLASH"
    STALE_RULEBOOK = "STALE_RULEBOOK"
    DOCKET_RECALLED = "DOCKET_RECALLED"


class QuarantineSeverity(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class ResyncAction(str, Enum):
    CONTINUE = "CONTINUE"
    DISCARD_UNEXPECTED_CLOSE = "DISCARD_UNEXPECTED_CLOSE"
    POP_MISMATCHED_FRAME = "POP_MISMATCHED_FRAME"
    DROP_EXCESS_NESTING = "DROP_EXCESS_NESTING"
    FLUSH_OPEN_FRAMES = "FLUSH_OPEN_FRAMES"
    HALT_DOCKET = "HALT_DOCKET"


@dataclass(frozen=True)
class QuarantineConfig:
    max_records_per_docket: int = 512
    excerpt_max_chars: int = 160

    def validate(self) -> None:
        if self.max_records_per_docket <= 0:
            raise ValueError("max_records_per_docket must be positive")
        if self.excerpt_max_chars < 16:
            raise ValueError("excerpt_max_chars must be >= 16")


@dataclass(frozen=True)
class ResyncDirective:
    error_code: QuarantineErrorCode
    action: ResyncAction
    severity: QuarantineSeverity
    should_drop_current_clause: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "error_code": self.error_code.value,
            "action": self.action.value,
            "severity": self.severity.value,
            "should_drop_current_clause": self.should_drop_current_clause,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FlaggedSpanRecord:
    record_id: str
    docket_id: str
    error_code: QuarantineErrorCode
    severity: QuarantineSeverity
    rulebook_version: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    excerpt: str
    resync_action: ResyncAction
    detail: dict[str, object] = field(default_factory=dict)

    @staticmethod
    def build_id(
        docket_id: str,
        error_code: QuarantineErrorCode,
        char_start: int,
        char_end: int,
        byte_start: int,
        rulebook_version: str,
    ) -> str:
        raw = f"{docket_id}|{error_code.value}|{char_start}|{char_end}|{byte_start}|{rulebook_version}"
        return "Q-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def to_storage_entry(self) -> QuarantineEntry:
        enriched = dict(self.detail)
        enriched["severity"] = self.severity.value
        enriched["resync_action"] = self.resync_action.value
        return QuarantineEntry(
            record_id=self.record_id,
            docket_id=self.docket_id,
            error_code=self.error_code.value,
            rulebook_version=self.rulebook_version,
            char_start=self.char_start,
            char_end=self.char_end,
            byte_start=self.byte_start,
            byte_end=self.byte_end,
            excerpt=self.excerpt,
            detail=enriched,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "docket_id": self.docket_id,
            "error_code": self.error_code.value,
            "severity": self.severity.value,
            "rulebook_version": self.rulebook_version,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "excerpt": self.excerpt,
            "resync_action": self.resync_action.value,
            "detail": dict(self.detail),
        }
