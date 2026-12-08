from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import threading

from .clause_intake.contracts import IntakeConfig
from .clause_intake.service import IntakeSessionManager
from .docket_store.contracts import (
    DocketHeader,
    DocketStatus,
    RulebookPolicy,
)
from .docket_store.service import DocketStore
from .flagged_spans.contracts import QuarantineConfig, QuarantineErrorCode
from .flagged_spans.service import FlaggedSpanIsolator
from .liability_clash.service import LiabilityClashArbiter
from .markup_lexer.contracts import LexerConfig
from .markup_lexer.service import MarkupLexer
from .review_fsm.contracts import FsmEventKind
from .review_fsm.service import ReviewStateMachine
from .span_stitcher.service import SpanStitcher
from .supersession.service import SupersessionService


@dataclass(frozen=True)
class PipelineConfig:
    data_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("APP_DATA_DIR", "/tmp/contract_clause_stream_data")
        )
    )
    intake: IntakeConfig = field(default_factory=IntakeConfig)
    lexer: LexerConfig = field(default_factory=LexerConfig)
    quarantine: QuarantineConfig = field(default_factory=QuarantineConfig)
    default_rulebook: RulebookPolicy = field(
        default_factory=lambda: RulebookPolicy(rulebook_version="rb-2026.1")
    )

    @classmethod
    def from_profile(cls, profile_path: Path, data_dir: Path | None = None) -> PipelineConfig:
        raw = json.loads(profile_path.read_text(encoding="utf-8"))
        intake_raw = raw.get("intake", {})
        lexer_raw = raw.get("lexer", {})
        rb_raw = raw.get("default_rulebook", {})
        q_raw = raw.get("quarantine", {})
        target_dir = data_dir or Path(
            os.environ.get("APP_DATA_DIR", "/tmp/contract_clause_stream_data")
        )
        return cls(
            data_dir=target_dir,
            intake=IntakeConfig(
                max_buffer_bytes=int(intake_raw.get("max_buffer_bytes", 65536)),
                high_watermark_ratio=float(intake_raw.get("high_watermark_ratio", 0.8)),
                low_watermark_ratio=float(intake_raw.get("low_watermark_ratio", 0.4)),
                max_active_sessions=int(intake_raw.get("max_active_sessions", 128)),
            ),
            lexer=LexerConfig(
                max_tag_chars=int(lexer_raw.get("max_tag_chars", 2048)),
                max_attr_count=int(lexer_raw.get("max_attr_count", 16)),
            ),
            quarantine=QuarantineConfig(
                max_records_per_docket=int(q_raw.get("max_records_per_docket", 512)),
                excerpt_max_chars=int(q_raw.get("excerpt_max_chars", 160)),
            ),
            default_rulebook=RulebookPolicy(
                rulebook_version=str(rb_raw.get("rulebook_version", "rb-2026.1")),
                max_liability_cap_ratio=float(rb_raw.get("max_liability_cap_ratio", 1.0)),
                cap_conflict_tolerance=float(rb_raw.get("cap_conflict_tolerance", 0.05)),
                allow_uncapped_indemnity=bool(rb_raw.get("allow_uncapped_indemnity", False)),
                allow_consequential_waiver_clash=bool(
                    rb_raw.get("allow_consequential_waiver_clash", False)
                ),
                max_nesting_depth=int(rb_raw.get("max_nesting_depth", 4)),
                early_emit_types=tuple(
                    rb_raw.get(
                        "early_emit_types",
                        ["definition", "notice", "governing_law", "recital", "schedule"],
                    )
                ),
                active=True,
            ),
        )


@dataclass
class _DocketStreamContext:
    docket_id: str
    policy: RulebookPolicy
    stitcher: SpanStitcher
    lexer: MarkupLexer
    fsm: ReviewStateMachine
    arbiter: LiabilityClashArbiter


class ContractReviewPipeline:
    """Coordinates intake, decoding, lexing, nested FSM, clash arbitration, quarantine, and WAL store."""

    def __init__(self, config: PipelineConfig | None = None) -> None:
        self._config = config or PipelineConfig()
        self._config.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._store = DocketStore(self._config.data_dir / "dockets.sqlite3")
        self._intake = IntakeSessionManager(self._config.intake)
        self._isolator = FlaggedSpanIsolator(self._config.quarantine)
        self._supersessions = SupersessionService(self._store)
        self._contexts: dict[str, _DocketStreamContext] = {}
        try:
            self._store.get_active_rulebook()
        except Exception:
            self._store.register_rulebook(self._config.default_rulebook, activate=True)

    @property
    def store(self) -> DocketStore:
        return self._store

    @property
    def intake(self) -> IntakeSessionManager:
        return self._intake

    @property
    def isolator(self) -> FlaggedSpanIsolator:
        return self._isolator

    @property
    def supersessions(self) -> SupersessionService:
        return self._supersessions

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def health(self) -> dict[str, object]:
        active = self._store.get_active_rulebook()
        return {
            "status": "ok",
            "journal_mode": self._store.journal_mode(),
            "active_rulebook": active.rulebook_version,
            "active_dockets": len(self._contexts),
            "intake": self._intake.summary(),
        }

    def register_rulebook(
        self,
        policy: RulebookPolicy,
        *,
        activate: bool = True,
        isolate_stale: bool = True,
    ) -> dict[str, object]:
        with self._lock:
            saved = self._store.register_rulebook(policy, activate=activate)
            isolated_count = 0
            affected_dockets: set[str] = set()
            if activate:
                # Propagate active rulebook version to all live stream arbiters.
                for ctx in self._contexts.values():
                    ctx.arbiter.notify_active_rulebook(saved.rulebook_version)
                if isolate_stale:
                    stale = self._store.find_stale_clauses(saved.rulebook_version)
                    records = self._isolator.isolate_stale_clauses(
                        stale,
                        active_rulebook_version=saved.rulebook_version,
                        reason="rulebook_upgrade",
                    )
                    by_docket: dict[str, list[str]] = {}
                    for clause in stale:
                        by_docket.setdefault(clause.docket_id, []).append(clause.clause_uid)
                        affected_dockets.add(clause.docket_id)
                    for d_id, uids in by_docket.items():
                        self._store.mark_clauses_quarantined(
                            d_id,
                            uids,
                            new_decision="QUARANTINE_STALE",
                        )
                    for rec in records:
                        self._store.record_quarantine(rec.to_storage_entry())
                        isolated_count += 1
            return {
                "rulebook": saved.to_dict(),
                "stale_clauses_isolated": isolated_count,
                "affected_dockets": sorted(affected_dockets),
            }

    def create_docket(
        self,
        docket_id: str,
        contract_title: str,
        counterparty: str,
        *,
        rulebook_version: str | None = None,
    ) -> DocketHeader:
        with self._lock:
            header = self._store.create_docket(
                docket_id=docket_id,
                contract_title=contract_title,
                counterparty=counterparty,
                rulebook_version=rulebook_version,
            )
            policy = self._store.get_rulebook(header.rulebook_version)
            active = self._store.get_active_rulebook()
            self._intake.open_session(docket_id, header.rulebook_version)
            arbiter = LiabilityClashArbiter(docket_id, policy)
            arbiter.notify_active_rulebook(active.rulebook_version)
            self._contexts[docket_id] = _DocketStreamContext(
                docket_id=docket_id,
                policy=policy,
                stitcher=SpanStitcher(strip_bom=True),
                lexer=MarkupLexer(self._config.lexer),
                fsm=ReviewStateMachine(docket_id, policy),
                arbiter=arbiter,
            )
            return header

    def feed_chunk(
        self,
        docket_id: str,
        payload: bytes,
        *,
        eof: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        with self._lock:
            header = self._store.get_docket(docket_id)
            if header.status == DocketStatus.RECALLED:
                raise RuntimeError(f"docket {docket_id} has been recalled")
            ctx = self._contexts.get(docket_id)
            if ctx is None:
                policy = self._store.get_rulebook(header.rulebook_version)
                active = self._store.get_active_rulebook()
                prior = self._store.list_clauses(docket_id, include_quarantined=False)
                self._intake.open_session(docket_id, header.rulebook_version)
                arbiter = LiabilityClashArbiter(docket_id, policy, prior_clauses=prior)
                arbiter.notify_active_rulebook(active.rulebook_version)
                ctx = _DocketStreamContext(
                    docket_id=docket_id,
                    policy=policy,
                    stitcher=SpanStitcher(strip_bom=True),
                    lexer=MarkupLexer(self._config.lexer),
                    fsm=ReviewStateMachine(docket_id, policy),
                    arbiter=arbiter,
                )
                self._contexts[docket_id] = ctx

            # Deterministic default key: identical retries of the same shard on
            # the same docket collapse to a single ingestion even when the
            # caller does not supply an explicit idempotency key.
            effective_key = idempotency_key or self._derive_idempotency_key(
                docket_id, payload, eof
            )
            signal = self._intake.push_chunk(
                docket_id, payload, eof=eof, idempotency_key=effective_key
            )
            envelopes, drain_signal = self._intake.drain_chunks(docket_id)

            new_clauses: list[dict[str, object]] = []
            new_flagged: list[dict[str, object]] = []

            for env in envelopes:
                decoded = ctx.stitcher.feed(env.payload, eof=env.eof)
                for issue in decoded.issues:
                    rec, is_new = self._isolator.isolate(
                        docket_id=docket_id,
                        error_code=QuarantineErrorCode.MALFORMED_UTF8,
                        rulebook_version=ctx.policy.rulebook_version,
                        char_start=issue.char_offset,
                        char_end=issue.char_offset + 1,
                        byte_start=issue.byte_start,
                        byte_end=issue.byte_end,
                        excerpt=issue.raw_hex,
                        detail={"message": issue.message},
                    )
                    if is_new:
                        self._store.record_quarantine(rec.to_storage_entry())
                        new_flagged.append(rec.to_dict())

                tokens = ctx.lexer.feed_chars(decoded.chars, eof=env.eof)
                events = ctx.fsm.feed_tokens(tokens)
                if env.eof:
                    events.extend(
                        ctx.fsm.finalize(
                            eof_char_offset=ctx.stitcher.char_offset,
                            eof_byte_offset=ctx.stitcher.byte_offset,
                        )
                    )

                for event in events:
                    if event.kind == FsmEventKind.ANOMALY_FLAGGED and event.anomaly is not None:
                        rec, is_new = self._isolator.isolate(
                            docket_id=docket_id,
                            error_code=event.anomaly.error_code,
                            rulebook_version=event.rulebook_version,
                            char_start=event.anomaly.char_start,
                            char_end=event.anomaly.char_end,
                            byte_start=event.anomaly.byte_start,
                            byte_end=event.anomaly.byte_end,
                            excerpt=event.anomaly.excerpt,
                            detail=event.anomaly.detail,
                            has_matching_ancestor=event.anomaly.has_matching_ancestor,
                        )
                        if is_new:
                            self._store.record_quarantine(rec.to_storage_entry())
                            new_flagged.append(rec.to_dict())
                    elif event.kind == FsmEventKind.CLAUSE_COMPLETED and event.clause is not None:
                        # Detect supplemental-agreement intent BEFORE arbitration so
                        # retired prior clauses cannot trigger a false cross-clause
                        # clash against the clause that replaces them.
                        intent = self._supersessions.intent_for(
                            event.clause.text,
                            attributes=event.clause.attributes,
                            clause_type=event.clause.clause_type,
                        )
                        supersession = None
                        if intent.is_supplement:
                            supersession = self._supersessions.apply(
                                docket_id=docket_id,
                                supplement_clause_id=event.clause.clause_id,
                                supplement_uid=event.clause.clause_uid,
                                intent=intent,
                            )
                            if supersession.superseded_uids:
                                ctx.arbiter.retire_clause_uids(supersession.superseded_uids)
                            if supersession.removed_quarantine_record_ids:
                                self._isolator.remove_records(
                                    docket_id,
                                    list(supersession.removed_quarantine_record_ids),
                                )
                                new_flagged = [
                                    item
                                    for item in new_flagged
                                    if item.get("record_id")
                                    not in set(supersession.removed_quarantine_record_ids)
                                ]

                        decision = ctx.arbiter.arbitrate(event.clause)
                        committed, _ = self._store.commit_clause(decision.clause)
                        entry: dict[str, object] = {
                            "clause": committed.to_dict(),
                            "arbitration": decision.to_dict(),
                        }
                        if supersession is not None:
                            entry["supersession"] = supersession.to_dict()
                        new_clauses.append(entry)

                        if decision.is_quarantined and decision.quarantine_code is not None:
                            rec, is_new = self._isolator.isolate(
                                docket_id=docket_id,
                                error_code=decision.quarantine_code,
                                rulebook_version=event.clause.rulebook_version,
                                char_start=event.clause.char_start,
                                char_end=event.clause.char_end,
                                byte_start=event.clause.byte_start,
                                byte_end=event.clause.byte_end,
                                excerpt=event.clause.text,
                                detail={
                                    "clause_id": event.clause.clause_id,
                                    "clause_uid": event.clause.clause_uid,
                                    "evidences": [e.to_dict() for e in decision.evidences],
                                },
                            )
                            if is_new:
                                self._store.record_quarantine(rec.to_storage_entry())
                                new_flagged.append(rec.to_dict())

            is_duplicate = len(envelopes) == 0
            if is_duplicate:
                # A retried shard must not advance the docket revision or mutate
                # its state; return the current header unchanged.
                updated = self._store.get_docket(docket_id)
            else:
                next_status = DocketStatus.SEALED if eof else header.status
                updated = self._store.advance_checkpoint(
                    docket_id,
                    expected_revision=header.revision,
                    last_byte_offset=ctx.stitcher.byte_offset,
                    last_char_offset=ctx.stitcher.char_offset,
                    status=next_status,
                )
            return {
                "docket": updated.to_dict(),
                "backpressure_on_push": signal.to_dict(),
                "backpressure_after_drain": drain_signal.to_dict(),
                "fsm": ctx.fsm.snapshot().to_dict(),
                "new_clauses": new_clauses,
                "new_flagged_spans": new_flagged,
                "duplicate_chunk": is_duplicate,
                "idempotency_key": effective_key,
            }

    @staticmethod
    def _derive_idempotency_key(docket_id: str, payload: bytes, eof: bool) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        return f"{docket_id}:{int(eof)}:{digest}"

    def get_docket_clauses(self, docket_id: str) -> dict[str, object]:
        with self._lock:
            header = self._store.get_docket(docket_id)
            clauses = self._store.list_clauses(docket_id, include_quarantined=True)
            quarantined = self._store.list_quarantine_records(docket_id)
            clean = [
                c.to_dict()
                for c in clauses
                if not c.quarantined and c.superseded_by is None
            ]
            isolated_clauses = [
                c.to_dict()
                for c in clauses
                if c.quarantined and c.superseded_by is None
            ]
            superseded_clauses = [
                c.to_dict() for c in clauses if c.superseded_by is not None
            ]
            return {
                "docket": header.to_dict(),
                "clean_clauses": clean,
                "quarantined_clauses": isolated_clauses,
                "superseded_clauses": superseded_clauses,
                "flagged_spans": [q.to_dict() for q in quarantined],
                "counts": {
                    "clean_clauses": len(clean),
                    "quarantined_clauses": len(isolated_clauses),
                    "superseded_clauses": len(superseded_clauses),
                    "flagged_spans": len(quarantined),
                },
            }

    def recall_docket(self, docket_id: str, *, reason: str = "contract_recalled") -> dict[str, object]:
        with self._lock:
            updated, affected = self._store.recall_docket(docket_id)
            try:
                self._intake.recall_session(docket_id)
            except Exception:
                pass
            records = self._isolator.isolate_recalled_clauses(
                docket_id,
                affected,
                rulebook_version=updated.rulebook_version,
                reason=reason,
            )
            for rec in records:
                self._store.record_quarantine(rec.to_storage_entry())
            self._contexts.pop(docket_id, None)
            return {
                "docket": updated.to_dict(),
                "isolated_clause_count": len(records),
                "flagged_spans": [r.to_dict() for r in records],
            }
