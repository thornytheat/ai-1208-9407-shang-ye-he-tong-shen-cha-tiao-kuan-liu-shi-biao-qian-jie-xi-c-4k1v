from __future__ import annotations

from dataclasses import dataclass, field

from ..docket_store.contracts import RulebookPolicy
from ..flagged_spans.contracts import QuarantineErrorCode
from ..markup_lexer.contracts import LexErrorCode, LexToken, TagKind, TokenKind
from .contracts import (
    ClauseRecord,
    FsmAnomaly,
    FsmEvent,
    FsmEventKind,
    FsmSnapshot,
    FsmState,
    RiskAnnotation,
)

_LEX_TO_QUARANTINE: dict[LexErrorCode, QuarantineErrorCode] = {
    LexErrorCode.UNCLOSED_TAG: QuarantineErrorCode.UNCLOSED_TAG,
    LexErrorCode.UNCLOSED_TAG_OVERFLOW: QuarantineErrorCode.UNCLOSED_TAG_OVERFLOW,
    LexErrorCode.INVALID_ATTRIBUTE: QuarantineErrorCode.INVALID_ATTRIBUTE,
}


@dataclass
class _OpenFrame:
    tag_kind: TagKind
    clause_id: str
    clause_type: str
    parent_clause_id: str | None
    depth: int
    attributes: tuple[tuple[str, str], ...]
    outer_char_start: int
    outer_byte_start: int
    body_char_start: int
    body_byte_start: int
    text_parts: list[str] = field(default_factory=list)
    risks: list[RiskAnnotation] = field(default_factory=list)
    last_char_end: int = 0
    last_byte_end: int = 0


class ReviewStateMachine:
    """Nested clause and risk review state machine bound to a versioned RulebookPolicy."""

    def __init__(self, docket_id: str, policy: RulebookPolicy) -> None:
        policy.validate()
        self._docket_id = docket_id
        self._policy = policy
        self._state = FsmState.IDLE
        self._stack: list[_OpenFrame] = []
        self._ignored_clause_opens = 0
        self._auto_clause_seq = 0
        self._clauses_completed = 0
        self._risks_annotated = 0
        self._anomalies_flagged = 0
        self._last_char_end = 0
        self._last_byte_end = 0

    @property
    def policy(self) -> RulebookPolicy:
        return self._policy

    @property
    def state(self) -> FsmState:
        return self._state

    def rebind_policy(self, policy: RulebookPolicy) -> None:
        policy.validate()
        self._policy = policy

    def snapshot(self) -> FsmSnapshot:
        clause_depth = sum(1 for f in self._stack if f.tag_kind == TagKind.CLAUSE)
        return FsmSnapshot(
            docket_id=self._docket_id,
            rulebook_version=self._policy.rulebook_version,
            state=self._state,
            open_clause_depth=clause_depth,
            open_frame_count=len(self._stack),
            clauses_completed=self._clauses_completed,
            risks_annotated=self._risks_annotated,
            anomalies_flagged=self._anomalies_flagged,
        )

    def feed_tokens(self, tokens: list[LexToken] | tuple[LexToken, ...]) -> list[FsmEvent]:
        if self._state == FsmState.FINALIZED and tokens:
            raise RuntimeError(f"FSM for docket {self._docket_id} is already finalized")

        events: list[FsmEvent] = []
        for token in tokens:
            self._last_char_end = max(self._last_char_end, token.char_end)
            self._last_byte_end = max(self._last_byte_end, token.byte_end)
            if token.kind == TokenKind.TEXT:
                self._handle_text(token, events)
            elif token.kind == TokenKind.OPEN_TAG:
                self._handle_open(token, events)
            elif token.kind == TokenKind.CLOSE_TAG:
                self._handle_close(token, events)
            elif token.kind == TokenKind.LEX_ERROR:
                self._handle_lex_error(token, events)
        return events

    def finalize(self, *, eof_char_offset: int | None = None, eof_byte_offset: int | None = None) -> list[FsmEvent]:
        if self._state == FsmState.FINALIZED:
            return []

        end_char = max(self._last_char_end, eof_char_offset or 0)
        end_byte = max(self._last_byte_end, eof_byte_offset or 0)
        events: list[FsmEvent] = []

        while self._stack:
            frame = self._stack.pop()
            self._anomalies_flagged += 1
            excerpt = "".join(frame.text_parts) or f"unclosed {frame.tag_kind.value} {frame.clause_id}"
            anomaly = FsmAnomaly(
                error_code=QuarantineErrorCode.EOF_TRUNCATED_CLAUSE,
                char_start=frame.outer_char_start,
                char_end=max(end_char, frame.outer_char_start),
                byte_start=frame.outer_byte_start,
                byte_end=max(end_byte, frame.outer_byte_start),
                excerpt=excerpt,
                detail={
                    "tag_kind": frame.tag_kind.value,
                    "clause_id": frame.clause_id,
                    "clause_type": frame.clause_type,
                    "depth": frame.depth,
                },
            )
            events.append(
                FsmEvent(
                    kind=FsmEventKind.ANOMALY_FLAGGED,
                    rulebook_version=self._policy.rulebook_version,
                    anomaly=anomaly,
                    char_start=anomaly.char_start,
                    char_end=anomaly.char_end,
                    byte_start=anomaly.byte_start,
                    byte_end=anomaly.byte_end,
                )
            )

        self._ignored_clause_opens = 0
        self._state = FsmState.FINALIZED
        return events

    def _handle_text(self, token: LexToken, events: list[FsmEvent]) -> None:
        if not self._stack:
            if token.text:
                events.append(
                    FsmEvent(
                        kind=FsmEventKind.CLEAN_TEXT,
                        rulebook_version=self._policy.rulebook_version,
                        text=token.text,
                        char_start=token.char_start,
                        char_end=token.char_end,
                        byte_start=token.byte_start,
                        byte_end=token.byte_end,
                    )
                )
            return

        top = self._stack[-1]
        top.text_parts.append(token.text)
        top.last_char_end = token.char_end
        top.last_byte_end = token.byte_end
        if top.tag_kind == TagKind.CLAUSE:
            # Propagate nested child prose to ancestor clauses only upon child close,
            # keeping frame buffers bounded and cleanly scoped.
            return

    def _handle_open(self, token: LexToken, events: list[FsmEvent]) -> None:
        assert token.tag_name is not None
        attrs = token.attr_dict()

        if token.tag_name == TagKind.CLAUSE:
            current_clause_depth = sum(1 for f in self._stack if f.tag_kind == TagKind.CLAUSE)
            if current_clause_depth >= self._policy.max_nesting_depth:
                self._ignored_clause_opens += 1
                self._anomalies_flagged += 1
                self._state = FsmState.RESYNCING
                anomaly = FsmAnomaly(
                    error_code=QuarantineErrorCode.DEPTH_EXCEEDED,
                    char_start=token.char_start,
                    char_end=token.char_end,
                    byte_start=token.byte_start,
                    byte_end=token.byte_end,
                    excerpt=token.text,
                    detail={
                        "depth": current_clause_depth + 1,
                        "max_nesting_depth": self._policy.max_nesting_depth,
                        "clause_id": attrs.get("id", ""),
                    },
                )
                events.append(
                    FsmEvent(
                        kind=FsmEventKind.ANOMALY_FLAGGED,
                        rulebook_version=self._policy.rulebook_version,
                        anomaly=anomaly,
                        char_start=token.char_start,
                        char_end=token.char_end,
                        byte_start=token.byte_start,
                        byte_end=token.byte_end,
                    )
                )
                return

            self._auto_clause_seq += 1
            clause_id = attrs.get("id") or f"AUTO-C{self._auto_clause_seq:04d}"
            clause_type = attrs.get("type", "general").strip().lower() or "general"
            parent_clause = self._innermost_clause()
            frame = _OpenFrame(
                tag_kind=TagKind.CLAUSE,
                clause_id=clause_id,
                clause_type=clause_type,
                parent_clause_id=parent_clause.clause_id if parent_clause else None,
                depth=current_clause_depth + 1,
                attributes=token.attributes,
                outer_char_start=token.char_start,
                outer_byte_start=token.byte_start,
                body_char_start=token.char_end,
                body_byte_start=token.byte_end,
                last_char_end=token.char_end,
                last_byte_end=token.byte_end,
            )
            self._stack.append(frame)
            self._state = FsmState.IN_CLAUSE
            events.append(
                FsmEvent(
                    kind=FsmEventKind.CLAUSE_OPENED,
                    rulebook_version=self._policy.rulebook_version,
                    text=clause_id,
                    char_start=token.char_start,
                    char_end=token.char_end,
                    byte_start=token.byte_start,
                    byte_end=token.byte_end,
                )
            )
            return

        # TagKind.RISK
        parent_clause = self._innermost_clause()
        frame = _OpenFrame(
            tag_kind=TagKind.RISK,
            clause_id=parent_clause.clause_id if parent_clause else "",
            clause_type=attrs.get("category", "general").strip().lower() or "general",
            parent_clause_id=parent_clause.clause_id if parent_clause else None,
            depth=len(self._stack) + 1,
            attributes=token.attributes,
            outer_char_start=token.char_start,
            outer_byte_start=token.byte_start,
            body_char_start=token.char_end,
            body_byte_start=token.byte_end,
            last_char_end=token.char_end,
            last_byte_end=token.byte_end,
        )
        self._stack.append(frame)
        self._state = FsmState.IN_RISK

    def _handle_close(self, token: LexToken, events: list[FsmEvent]) -> None:
        assert token.tag_name is not None
        if token.tag_name == TagKind.CLAUSE and self._ignored_clause_opens > 0:
            self._ignored_clause_opens -= 1
            self._refresh_state()
            return

        if not self._stack:
            self._emit_mismatch(token, "unexpected closing tag with empty stack", False, events)
            return

        if self._stack[-1].tag_kind == token.tag_name:
            frame = self._stack.pop()
            self._complete_frame(frame, token, events)
            self._refresh_state()
            return

        # Check if a matching ancestor exists deeper in the stack.
        match_idx = None
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx].tag_kind == token.tag_name:
                match_idx = idx
                break

        if match_idx is None:
            self._emit_mismatch(
                token,
                f"closing {token.tag_name.value} has no matching open tag",
                False,
                events,
            )
            return

        # Unwind unclosed inner frames as TAG_MISMATCH before closing the matched ancestor.
        while len(self._stack) - 1 > match_idx:
            orphan = self._stack.pop()
            self._anomalies_flagged += 1
            anomaly = FsmAnomaly(
                error_code=QuarantineErrorCode.TAG_MISMATCH,
                char_start=orphan.outer_char_start,
                char_end=token.char_start,
                byte_start=orphan.outer_byte_start,
                byte_end=token.byte_start,
                excerpt="".join(orphan.text_parts) or orphan.tag_kind.value,
                detail={
                    "unclosed_tag": orphan.tag_kind.value,
                    "closed_by": token.tag_name.value,
                    "clause_id": orphan.clause_id,
                },
                has_matching_ancestor=True,
            )
            events.append(
                FsmEvent(
                    kind=FsmEventKind.ANOMALY_FLAGGED,
                    rulebook_version=self._policy.rulebook_version,
                    anomaly=anomaly,
                    char_start=anomaly.char_start,
                    char_end=anomaly.char_end,
                    byte_start=anomaly.byte_start,
                    byte_end=anomaly.byte_end,
                )
            )

        matched = self._stack.pop()
        self._complete_frame(matched, token, events)
        self._refresh_state()

    def _complete_frame(
        self,
        frame: _OpenFrame,
        close_token: LexToken,
        events: list[FsmEvent],
    ) -> None:
        body_text = "".join(frame.text_parts)
        if frame.tag_kind == TagKind.RISK:
            attrs = dict(frame.attributes)
            annotation = RiskAnnotation(
                level=attrs.get("level", "medium").strip().lower() or "medium",
                category=attrs.get("category", "general").strip().lower() or "general",
                note=attrs.get("note", ""),
                text=body_text,
                parent_clause_id=frame.parent_clause_id,
                char_start=frame.outer_char_start,
                char_end=close_token.char_end,
                byte_start=frame.outer_byte_start,
                byte_end=close_token.byte_end,
                attributes=frame.attributes,
            )
            self._risks_annotated += 1
            parent_clause = self._innermost_clause()
            if parent_clause is not None:
                parent_clause.risks.append(annotation)
            events.append(
                FsmEvent(
                    kind=FsmEventKind.RISK_ANNOTATED,
                    rulebook_version=self._policy.rulebook_version,
                    risk=annotation,
                    char_start=annotation.char_start,
                    char_end=annotation.char_end,
                    byte_start=annotation.byte_start,
                    byte_end=annotation.byte_end,
                )
            )
            return

        clause_uid = f"{self._docket_id}:{frame.clause_id}:{frame.outer_char_start}"
        record = ClauseRecord(
            clause_uid=clause_uid,
            docket_id=self._docket_id,
            clause_id=frame.clause_id,
            clause_type=frame.clause_type,
            parent_clause_id=frame.parent_clause_id,
            depth=frame.depth,
            rulebook_version=self._policy.rulebook_version,
            char_start=frame.outer_char_start,
            char_end=close_token.char_end,
            byte_start=frame.outer_byte_start,
            byte_end=close_token.byte_end,
            body_char_start=frame.body_char_start,
            body_char_end=close_token.char_start,
            text=body_text,
            attributes=frame.attributes,
            risk_annotations=tuple(frame.risks),
        )
        self._clauses_completed += 1
        events.append(
            FsmEvent(
                kind=FsmEventKind.CLAUSE_COMPLETED,
                rulebook_version=self._policy.rulebook_version,
                clause=record,
                char_start=record.char_start,
                char_end=record.char_end,
                byte_start=record.byte_start,
                byte_end=record.byte_end,
            )
        )

    def _handle_lex_error(self, token: LexToken, events: list[FsmEvent]) -> None:
        self._anomalies_flagged += 1
        self._state = FsmState.RESYNCING
        q_code = _LEX_TO_QUARANTINE.get(
            token.error_code or LexErrorCode.INVALID_ATTRIBUTE,
            QuarantineErrorCode.INVALID_ATTRIBUTE,
        )
        anomaly = FsmAnomaly(
            error_code=q_code,
            char_start=token.char_start,
            char_end=token.char_end,
            byte_start=token.byte_start,
            byte_end=token.byte_end,
            excerpt=token.text,
            detail={"lex_detail": token.error_detail},
        )
        events.append(
            FsmEvent(
                kind=FsmEventKind.ANOMALY_FLAGGED,
                rulebook_version=self._policy.rulebook_version,
                anomaly=anomaly,
                char_start=token.char_start,
                char_end=token.char_end,
                byte_start=token.byte_start,
                byte_end=token.byte_end,
            )
        )
        self._refresh_state()

    def _emit_mismatch(
        self,
        token: LexToken,
        reason: str,
        has_ancestor: bool,
        events: list[FsmEvent],
    ) -> None:
        self._anomalies_flagged += 1
        self._state = FsmState.RESYNCING
        anomaly = FsmAnomaly(
            error_code=QuarantineErrorCode.TAG_MISMATCH,
            char_start=token.char_start,
            char_end=token.char_end,
            byte_start=token.byte_start,
            byte_end=token.byte_end,
            excerpt=token.text,
            detail={"reason": reason, "tag_name": token.tag_name.value if token.tag_name else ""},
            has_matching_ancestor=has_ancestor,
        )
        events.append(
            FsmEvent(
                kind=FsmEventKind.ANOMALY_FLAGGED,
                rulebook_version=self._policy.rulebook_version,
                anomaly=anomaly,
                char_start=token.char_start,
                char_end=token.char_end,
                byte_start=token.byte_start,
                byte_end=token.byte_end,
            )
        )
        self._refresh_state()

    def _innermost_clause(self) -> _OpenFrame | None:
        for frame in reversed(self._stack):
            if frame.tag_kind == TagKind.CLAUSE:
                return frame
        return None

    def _refresh_state(self) -> None:
        if not self._stack:
            self._state = FsmState.IDLE
        elif self._stack[-1].tag_kind == TagKind.RISK:
            self._state = FsmState.IN_RISK
        else:
            self._state = FsmState.IN_CLAUSE
