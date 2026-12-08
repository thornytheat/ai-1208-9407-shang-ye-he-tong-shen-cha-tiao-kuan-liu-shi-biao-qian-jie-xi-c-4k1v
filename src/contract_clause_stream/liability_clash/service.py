from __future__ import annotations

import re

from ..docket_store.contracts import CommittedClause, RulebookPolicy
from ..flagged_spans.contracts import QuarantineErrorCode
from ..review_fsm.contracts import ClauseRecord
from .contracts import (
    ArbitrationAction,
    ArbitrationDecision,
    BufferPolicy,
    ClashEvidence,
    ClashKind,
    LiabilityProfile,
)

_LIABILITY_TYPES = frozenset(
    {
        "indemnity",
        "liability_cap",
        "limitation_of_liability",
        "warranty",
        "liquidated_damages",
        "breach",
        "damages",
    }
)

_UNCAPPED_PATTERNS = (
    re.compile(r"无限连带责任|无限赔偿|赔偿无上限|责任无上限|全额赔偿", re.IGNORECASE),
    re.compile(r"\b(?:unlimited\s+liability|uncapped\s+indemnit\w*|without\s+(?:any\s+)?cap|no\s+limit\s+on\s+liability)\b", re.IGNORECASE),
)

_CAP_PERCENT_PATTERNS = (
    re.compile(
        r"(?:不超过|上限(?:为|不超过)?|限额(?:为)?|cap(?:ped)?\s*(?:at|of)?|not\s+exceed|limit(?:ed)?\s+to)[^%\n]{0,28}?(\d+(?:\.\d+)?)\s*%",
        re.IGNORECASE,
    ),
    re.compile(
        r"(\d+(?:\.\d+)?)\s*%\s*(?:of\s+(?:the\s+)?(?:contract|purchase|total|aggregate|agreement)\s*(?:value|price|fees|amount)|合同总额|合同金额|采购总价)",
        re.IGNORECASE,
    ),
)

_EXCLUDES_CONSEQUENTIAL_PATTERNS = (
    re.compile(r"不承担(?:任何)?间接损失|排除间接损失|免除间接损失|不赔付间接损失", re.IGNORECASE),
    re.compile(
        r"\b(?:excludes?\s+(?:all\s+)?(?:indirect\s+and\s+)?consequential\s+damages|no\s+(?:indirect\s+or\s+)?consequential\s+damages|waive[sd]?\s+consequential\s+damages|not\s+be\s+liable\s+for\s+(?:any\s+)?(?:indirect\s+or\s+)?consequential)\b",
        re.IGNORECASE,
    ),
)

_INCLUDES_CONSEQUENTIAL_PATTERNS = (
    re.compile(r"(?<!不)包含(?:一切|全部)?间接损失|(?<!不)包括(?:一切|全部)?间接损失|(?<!不)承担(?:一切|全部)?间接损失", re.IGNORECASE),
    re.compile(
        r"\b(?:including\s+(?:all\s+)?(?:indirect\s+and\s+)?consequential\s+damages|(?<!not\s)liable\s+for\s+(?:all\s+)?(?:indirect\s+and\s+)?consequential\s+damages|covers?\s+consequential\s+damages)\b",
        re.IGNORECASE,
    ),
)

_GENERAL_LIABILITY_CUES = re.compile(
    r"赔偿|违约金|连带责任|免责|indemnit|liabilit|damages|liquidated",
    re.IGNORECASE,
)


class LiabilityClashArbiter:
    """Policy arbiter deciding early emission vs. full-clause buffering and clash quarantine."""

    def __init__(
        self,
        docket_id: str,
        policy: RulebookPolicy,
        *,
        prior_clauses: list[CommittedClause] | None = None,
    ) -> None:
        policy.validate()
        self._docket_id = docket_id
        self._policy = policy
        self._active_rulebook_version = policy.rulebook_version
        self._committed_liability: list[CommittedClause] = []
        if prior_clauses:
            for item in prior_clauses:
                if not item.quarantined and (
                    item.cap_ratio is not None
                    or item.uncapped_indemnity
                    or item.excludes_consequential
                    or item.includes_consequential
                ):
                    self._committed_liability.append(item)

    @property
    def policy(self) -> RulebookPolicy:
        return self._policy

    @property
    def active_rulebook_version(self) -> str:
        return self._active_rulebook_version

    def notify_active_rulebook(self, active_version: str) -> None:
        """Propagate newer rulebook version so stale clauses are quarantined instead of committed."""
        if active_version and active_version.strip():
            self._active_rulebook_version = active_version.strip()

    def upgrade_policy(self, new_policy: RulebookPolicy) -> None:
        new_policy.validate()
        self._policy = new_policy
        self._active_rulebook_version = new_policy.rulebook_version

    def classify_buffering(
        self,
        clause_type: str,
        partial_text: str = "",
        *,
        has_high_risk: bool = False,
    ) -> BufferPolicy:
        norm_type = clause_type.strip().lower()
        if has_high_risk or norm_type in _LIABILITY_TYPES:
            return BufferPolicy.HOLD_UNTIL_CLAUSE_END
        if partial_text and _GENERAL_LIABILITY_CUES.search(partial_text):
            return BufferPolicy.HOLD_UNTIL_CLAUSE_END
        if norm_type in self._policy.early_emit_types:
            return BufferPolicy.EARLY_EMIT_ELIGIBLE
        return BufferPolicy.HOLD_UNTIL_CLAUSE_END

    def analyze_profile(self, clause: ClauseRecord) -> LiabilityProfile:
        combined = clause.text + " " + " ".join(r.text + " " + r.note for r in clause.risk_annotations)
        cues: list[str] = []

        uncapped = any(pat.search(combined) for pat in _UNCAPPED_PATTERNS)
        if uncapped:
            cues.append("uncapped_indemnity")

        cap_ratio = self._extract_cap_ratio(combined)
        if cap_ratio is not None:
            cues.append(f"cap_ratio={cap_ratio:.4f}")

        excludes_conseq = any(pat.search(combined) for pat in _EXCLUDES_CONSEQUENTIAL_PATTERNS)
        if excludes_conseq:
            cues.append("excludes_consequential")

        includes_conseq = any(pat.search(combined) for pat in _INCLUDES_CONSEQUENTIAL_PATTERNS)
        if includes_conseq:
            cues.append("includes_consequential")

        high_risk_count = sum(
            1 for r in clause.risk_annotations if r.level in ("high", "critical")
        )
        if high_risk_count > 0:
            cues.append(f"high_risk={high_risk_count}")

        norm_type = clause.clause_type.strip().lower()
        is_liability = (
            norm_type in _LIABILITY_TYPES
            or uncapped
            or cap_ratio is not None
            or excludes_conseq
            or includes_conseq
            or bool(_GENERAL_LIABILITY_CUES.search(combined))
        )
        return LiabilityProfile(
            is_liability_bearing=is_liability,
            cap_ratio=cap_ratio,
            uncapped_indemnity=uncapped,
            excludes_consequential=excludes_conseq,
            includes_consequential=includes_conseq,
            high_risk_count=high_risk_count,
            matched_cues=tuple(cues),
        )

    def arbitrate(self, clause: ClauseRecord) -> ArbitrationDecision:
        profile = self.analyze_profile(clause)
        risk_dicts = tuple(r.to_dict() for r in clause.risk_annotations)

        # Step 1: Rulebook version propagation guard.
        if clause.rulebook_version != self._active_rulebook_version:
            evidence = ClashEvidence(
                clash_kind=ClashKind.STALE_RULEBOOK_VERSION,
                summary=(
                    f"clause {clause.clause_id} bound to stale rulebook {clause.rulebook_version} "
                    f"(active={self._active_rulebook_version})"
                ),
                expected_rulebook_version=self._active_rulebook_version,
            )
            committed = self._to_committed(
                clause,
                profile,
                risk_dicts,
                decision=ArbitrationAction.QUARANTINE_STALE.value,
                quarantined=True,
            )
            return ArbitrationDecision(
                action=ArbitrationAction.QUARANTINE_STALE,
                clause=committed,
                profile=profile,
                evidences=(evidence,),
                quarantine_code=QuarantineErrorCode.STALE_RULEBOOK,
            )

        # Step 2: Early emit clean informational clauses without liability triggers.
        norm_type = clause.clause_type.strip().lower()
        if (
            norm_type in self._policy.early_emit_types
            and not profile.is_liability_bearing
            and profile.high_risk_count == 0
        ):
            committed = self._to_committed(
                clause,
                profile,
                risk_dicts,
                decision=ArbitrationAction.EARLY_EMIT.value,
                quarantined=False,
            )
            return ArbitrationDecision(
                action=ArbitrationAction.EARLY_EMIT,
                clause=committed,
                profile=profile,
                evidences=(),
                quarantine_code=None,
            )

        # Step 3: Full-clause and cross-clause liability conflict detection.
        evidences: list[ClashEvidence] = []
        self._check_policy_limits(clause, profile, evidences)
        self._check_self_contradiction(clause, profile, evidences)
        self._check_cross_clause_clashes(clause, profile, evidences)

        if evidences:
            committed = self._to_committed(
                clause,
                profile,
                risk_dicts,
                decision=ArbitrationAction.QUARANTINE_CLASH.value,
                quarantined=True,
            )
            return ArbitrationDecision(
                action=ArbitrationAction.QUARANTINE_CLASH,
                clause=committed,
                profile=profile,
                evidences=tuple(evidences),
                quarantine_code=QuarantineErrorCode.LIABILITY_CLASH,
            )

        committed = self._to_committed(
            clause,
            profile,
            risk_dicts,
            decision=ArbitrationAction.COMMIT_CLEAN.value,
            quarantined=False,
        )
        if profile.is_liability_bearing:
            self._committed_liability.append(committed)
        return ArbitrationDecision(
            action=ArbitrationAction.COMMIT_CLEAN,
            clause=committed,
            profile=profile,
            evidences=(),
            quarantine_code=None,
        )

    def _check_policy_limits(
        self,
        clause: ClauseRecord,
        profile: LiabilityProfile,
        out: list[ClashEvidence],
    ) -> None:
        if profile.uncapped_indemnity and not self._policy.allow_uncapped_indemnity:
            out.append(
                ClashEvidence(
                    clash_kind=ClashKind.UNCAPPED_POLICY_BREACH,
                    summary=f"clause {clause.clause_id} grants uncapped indemnity disallowed by {self._policy.rulebook_version}",
                    expected_rulebook_version=self._policy.rulebook_version,
                )
            )
        if profile.cap_ratio is not None:
            ceiling = self._policy.max_liability_cap_ratio + self._policy.cap_conflict_tolerance
            if profile.cap_ratio > ceiling:
                out.append(
                    ClashEvidence(
                        clash_kind=ClashKind.CAP_CEILING_EXCEEDED,
                        summary=(
                            f"clause {clause.clause_id} cap_ratio={profile.cap_ratio:.2f} exceeds "
                            f"rulebook ceiling={self._policy.max_liability_cap_ratio:.2f}"
                        ),
                        expected_rulebook_version=self._policy.rulebook_version,
                        observed_cap_ratio=profile.cap_ratio,
                        reference_cap_ratio=self._policy.max_liability_cap_ratio,
                    )
                )

    def _check_self_contradiction(
        self,
        clause: ClauseRecord,
        profile: LiabilityProfile,
        out: list[ClashEvidence],
    ) -> None:
        if profile.uncapped_indemnity and profile.cap_ratio is not None:
            out.append(
                ClashEvidence(
                    clash_kind=ClashKind.SELF_CONTRADICTORY_CLAUSE,
                    summary=(
                        f"clause {clause.clause_id} simultaneously asserts uncapped indemnity "
                        f"and cap_ratio={profile.cap_ratio:.2f}"
                    ),
                    observed_cap_ratio=profile.cap_ratio,
                )
            )
        if (
            profile.excludes_consequential
            and profile.includes_consequential
            and not self._policy.allow_consequential_waiver_clash
        ):
            out.append(
                ClashEvidence(
                    clash_kind=ClashKind.CONSEQUENTIAL_DAMAGES_CLASH,
                    summary=f"clause {clause.clause_id} both excludes and includes consequential damages",
                )
            )

    def _check_cross_clause_clashes(
        self,
        clause: ClauseRecord,
        profile: LiabilityProfile,
        out: list[ClashEvidence],
    ) -> None:
        for prior in self._committed_liability:
            if profile.uncapped_indemnity and prior.cap_ratio is not None:
                out.append(
                    ClashEvidence(
                        clash_kind=ClashKind.UNCAPPED_VS_CAPPED_CLASH,
                        summary=(
                            f"clause {clause.clause_id} uncapped indemnity conflicts with "
                            f"prior capped clause {prior.clause_id} (cap={prior.cap_ratio:.2f})"
                        ),
                        conflicting_clause_id=prior.clause_id,
                        conflicting_char_start=prior.char_start,
                        conflicting_char_end=prior.char_end,
                        reference_cap_ratio=prior.cap_ratio,
                    )
                )
            elif profile.cap_ratio is not None and prior.uncapped_indemnity:
                out.append(
                    ClashEvidence(
                        clash_kind=ClashKind.UNCAPPED_VS_CAPPED_CLASH,
                        summary=(
                            f"clause {clause.clause_id} cap={profile.cap_ratio:.2f} conflicts with "
                            f"prior uncapped clause {prior.clause_id}"
                        ),
                        conflicting_clause_id=prior.clause_id,
                        conflicting_char_start=prior.char_start,
                        conflicting_char_end=prior.char_end,
                        observed_cap_ratio=profile.cap_ratio,
                    )
                )
            elif profile.cap_ratio is not None and prior.cap_ratio is not None:
                if abs(profile.cap_ratio - prior.cap_ratio) > self._policy.cap_conflict_tolerance:
                    out.append(
                        ClashEvidence(
                            clash_kind=ClashKind.CAP_RATIO_CONTRADICTION,
                            summary=(
                                f"clause {clause.clause_id} cap={profile.cap_ratio:.2f} contradicts "
                                f"prior clause {prior.clause_id} cap={prior.cap_ratio:.2f}"
                            ),
                            conflicting_clause_id=prior.clause_id,
                            conflicting_char_start=prior.char_start,
                            conflicting_char_end=prior.char_end,
                            observed_cap_ratio=profile.cap_ratio,
                            reference_cap_ratio=prior.cap_ratio,
                        )
                    )

            if not self._policy.allow_consequential_waiver_clash:
                if (profile.includes_consequential and prior.excludes_consequential) or (
                    profile.excludes_consequential and prior.includes_consequential
                ):
                    out.append(
                        ClashEvidence(
                            clash_kind=ClashKind.CONSEQUENTIAL_DAMAGES_CLASH,
                            summary=(
                                f"clause {clause.clause_id} consequential damages term conflicts "
                                f"with prior clause {prior.clause_id}"
                            ),
                            conflicting_clause_id=prior.clause_id,
                            conflicting_char_start=prior.char_start,
                            conflicting_char_end=prior.char_end,
                        )
                    )

    @staticmethod
    def _extract_cap_ratio(text: str) -> float | None:
        matches: list[float] = []
        for pattern in _CAP_PERCENT_PATTERNS:
            for found in pattern.finditer(text):
                try:
                    pct = float(found.group(1))
                except ValueError:
                    continue
                if 0.0 < pct <= 1000.0:
                    matches.append(round(pct / 100.0, 4))
        if not matches:
            return None
        return matches[0]

    def _to_committed(
        self,
        clause: ClauseRecord,
        profile: LiabilityProfile,
        risk_dicts: tuple[dict[str, object], ...],
        *,
        decision: str,
        quarantined: bool,
    ) -> CommittedClause:
        return CommittedClause(
            clause_uid=clause.clause_uid,
            docket_id=self._docket_id,
            clause_id=clause.clause_id,
            clause_type=clause.clause_type,
            parent_clause_id=clause.parent_clause_id,
            rulebook_version=clause.rulebook_version,
            char_start=clause.char_start,
            char_end=clause.char_end,
            byte_start=clause.byte_start,
            byte_end=clause.byte_end,
            decision=decision,
            cap_ratio=profile.cap_ratio,
            uncapped_indemnity=profile.uncapped_indemnity,
            excludes_consequential=profile.excludes_consequential,
            includes_consequential=profile.includes_consequential,
            text=clause.text,
            risk_annotations=risk_dicts,
            quarantined=quarantined,
        )
