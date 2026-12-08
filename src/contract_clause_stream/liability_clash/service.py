from __future__ import annotations

import re

from ..docket_store.contracts import CommittedClause, RulebookPolicy
from ..flagged_spans.contracts import QuarantineErrorCode
from ..review_fsm.contracts import ClauseRecord
from .cap_policy import (
    SCOPE_UNKNOWN,
    CapAnalysis,
    CapMention,
    extract_cap_analysis,
    normalize_explicit_scope,
    tier_ceiling_breaches,
)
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
        # Memoized scope analysis keyed by clause uid so each persisted prior is
        # parsed at most once, turning cross-clause comparison into O(n).
        self._mention_cache: dict[str, tuple[CapMention, ...]] = {}
        # Scope-aware indexes keep cross-clause arbitration linear in the number
        # of distinct scopes instead of quadratic in the number of clauses.
        self._latest_cap_by_scope: dict[str, CommittedClause] = {}
        self._any_capped_prior: CommittedClause | None = None
        self._uncapped_prior: CommittedClause | None = None
        self._excludes_consequential_prior: CommittedClause | None = None
        self._includes_consequential_prior: CommittedClause | None = None
        if prior_clauses:
            for item in prior_clauses:
                if not item.quarantined and (
                    item.cap_ratio is not None
                    or item.uncapped_indemnity
                    or item.excludes_consequential
                    or item.includes_consequential
                ):
                    self._committed_liability.append(item)
                    self._index_committed(item)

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

    def retire_clause_uids(self, superseded_uids: tuple[str, ...]) -> None:
        """Drop superseded clauses from in-memory clash comparison state."""
        retired = set(superseded_uids)
        if not retired:
            return
        self._committed_liability = [
            item for item in self._committed_liability if item.clause_uid not in retired
        ]
        for uid in retired:
            self._mention_cache.pop(uid, None)
        # Rebuild the lightweight indexes from the surviving clauses.
        self._latest_cap_by_scope = {}
        self._any_capped_prior = None
        self._uncapped_prior = None
        self._excludes_consequential_prior = None
        self._includes_consequential_prior = None
        for item in self._committed_liability:
            self._index_committed(item)

    def _index_committed(self, item: CommittedClause) -> None:
        if item.uncapped_indemnity:
            self._uncapped_prior = item
        if item.cap_ratio is not None:
            self._any_capped_prior = item
        if item.excludes_consequential:
            self._excludes_consequential_prior = item
        if item.includes_consequential:
            self._includes_consequential_prior = item
        for mention in self._mentions_from_committed(item):
            if mention.scope_label != SCOPE_UNKNOWN:
                self._latest_cap_by_scope[mention.scope_label] = item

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

        attr_map = {key.lower(): value for key, value in clause.attributes}
        explicit_scope = normalize_explicit_scope(attr_map.get("scope"))
        cap_analysis = extract_cap_analysis(
            clause.text,
            explicit_scope=explicit_scope,
            clause_type=clause.clause_type,
        )
        cap_ratio = cap_analysis.primary_ratio
        if cap_ratio is not None:
            cues.append(f"cap_ratio={cap_ratio:.4f}")
            cues.extend(f"scope={scope}" for scope in cap_analysis.scopes)
        if cap_analysis.is_tiered:
            cues.append(
                "tiered=" + ",".join(f"{ratio:.4f}" for ratio in cap_analysis.tier_ratios)
            )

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
            cap_scopes=cap_analysis.scopes,
            tier_ratios=tuple(tier.ratio for tier in cap_analysis.tiers),
            is_tiered=cap_analysis.is_tiered,
            cap_analysis=cap_analysis,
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
            self._index_committed(committed)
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

        analysis = self._require_analysis(profile)
        if analysis is None:
            return

        # Check every cap mention/tier against the rulebook ceiling so an
        # over-standard rung of a tiered ladder is never silently skipped.
        breaches = tier_ceiling_breaches(
            analysis,
            ceiling_ratio=self._policy.max_liability_cap_ratio,
            tolerance=self._policy.cap_conflict_tolerance,
        )
        for mention in breaches:
            kind = (
                ClashKind.TIER_CAP_CEILING_EXCEEDED
                if mention.tier_label is not None
                else ClashKind.CAP_CEILING_EXCEEDED
            )
            anchor = self._sentence_evidence(clause, mention)
            out.append(
                ClashEvidence(
                    clash_kind=kind,
                    summary=(
                        f"clause {clause.clause_id} {mention.scope_label} cap_ratio={mention.ratio:.2f} "
                        f"exceeds rulebook ceiling={self._policy.max_liability_cap_ratio:.2f}"
                        + (f" (tier={mention.tier_label})" if mention.tier_label else "")
                    ),
                    expected_rulebook_version=self._policy.rulebook_version,
                    observed_cap_ratio=mention.ratio,
                    reference_cap_ratio=self._policy.max_liability_cap_ratio,
                    scope_label=mention.scope_label,
                    tier_label=mention.tier_label,
                    **anchor,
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
        analysis = self._require_analysis(profile)
        current_mentions = analysis.mentions if analysis is not None else ()

        # Uncapped indemnity vs. any prior cap, and vice versa.
        if profile.uncapped_indemnity and self._any_capped_prior is not None:
            prior = self._any_capped_prior
            anchor_mention = current_mentions[0] if current_mentions else None
            anchor = self._sentence_evidence(clause, anchor_mention) if anchor_mention else {}
            out.append(
                ClashEvidence(
                    clash_kind=ClashKind.UNCAPPED_VS_CAPPED_CLASH,
                    summary=(
                        f"clause {clause.clause_id} uncapped indemnity conflicts with "
                        f"prior capped clause {prior.clause_id}"
                    ),
                    conflicting_clause_id=prior.clause_id,
                    conflicting_char_start=prior.char_start,
                    conflicting_char_end=prior.char_end,
                    reference_cap_ratio=prior.cap_ratio,
                    **anchor,
                )
            )
        elif (current_mentions or profile.cap_ratio is not None) and self._uncapped_prior is not None:
            prior = self._uncapped_prior
            anchor_mention = current_mentions[0] if current_mentions else None
            anchor = self._sentence_evidence(clause, anchor_mention) if anchor_mention else {}
            out.append(
                ClashEvidence(
                    clash_kind=ClashKind.UNCAPPED_VS_CAPPED_CLASH,
                    summary=(
                        f"clause {clause.clause_id} capped liability conflicts with "
                        f"prior uncapped clause {prior.clause_id}"
                    ),
                    conflicting_clause_id=prior.clause_id,
                    conflicting_char_start=prior.char_start,
                    conflicting_char_end=prior.char_end,
                    observed_cap_ratio=profile.cap_ratio,
                    **anchor,
                )
            )

        self._check_scoped_cap_contradictions(clause, current_mentions, out)

        if not self._policy.allow_consequential_waiver_clash:
            prior_conseq: CommittedClause | None = None
            if profile.includes_consequential:
                prior_conseq = self._excludes_consequential_prior
            elif profile.excludes_consequential:
                prior_conseq = self._includes_consequential_prior
            if prior_conseq is not None:
                out.append(
                    ClashEvidence(
                        clash_kind=ClashKind.CONSEQUENTIAL_DAMAGES_CLASH,
                        summary=(
                            f"clause {clause.clause_id} consequential damages term conflicts "
                            f"with prior clause {prior_conseq.clause_id}"
                        ),
                        conflicting_clause_id=prior_conseq.clause_id,
                        conflicting_char_start=prior_conseq.char_start,
                        conflicting_char_end=prior_conseq.char_end,
                    )
                )

    def _check_scoped_cap_contradictions(
        self,
        clause: ClauseRecord,
        current_mentions: tuple[CapMention, ...],
        out: list[ClashEvidence],
    ) -> None:
        tolerance = self._policy.cap_conflict_tolerance
        for mention in current_mentions:
            if mention.scope_label == SCOPE_UNKNOWN:
                # Without a determinable scope we cannot assert a contradiction;
                # this is the false-positive guard the legal review requires.
                continue
            prior = self._latest_cap_by_scope.get(mention.scope_label)
            if prior is None:
                continue
            prior_mentions = self._mentions_from_committed(prior)
            matching = [
                candidate
                for candidate in prior_mentions
                if candidate.scope_label == mention.scope_label
            ]
            reference = matching[0].ratio if matching else (prior.cap_ratio or 0.0)
            if abs(mention.ratio - reference) <= tolerance:
                continue
            anchor = self._sentence_evidence(clause, mention)
            out.append(
                ClashEvidence(
                    clash_kind=ClashKind.CAP_RATIO_CONTRADICTION,
                    summary=(
                        f"clause {clause.clause_id} {mention.scope_label} cap={mention.ratio:.2f} "
                        f"contradicts prior clause {prior.clause_id} same-scope cap={reference:.2f}"
                    ),
                    conflicting_clause_id=prior.clause_id,
                    conflicting_char_start=prior.char_start,
                    conflicting_char_end=prior.char_end,
                    observed_cap_ratio=mention.ratio,
                    reference_cap_ratio=reference,
                    scope_label=mention.scope_label,
                    tier_label=mention.tier_label,
                    **anchor,
                )
            )

    @staticmethod
    def _require_analysis(profile: LiabilityProfile) -> CapAnalysis | None:
        analysis = profile.cap_analysis
        return analysis if isinstance(analysis, CapAnalysis) else None

    def _mentions_from_committed(self, prior: CommittedClause) -> tuple[CapMention, ...]:
        """Rebuild scope-tagged mentions from a persisted clause, at most once per uid."""
        cached = self._mention_cache.get(prior.clause_uid)
        if cached is not None:
            return cached
        mentions = self._build_prior_mentions(prior)
        # Bound the memoization footprint on very large dockets.
        if len(self._mention_cache) >= 2048:
            self._mention_cache.clear()
        self._mention_cache[prior.clause_uid] = mentions
        return mentions

    @staticmethod
    def _build_prior_mentions(prior: CommittedClause) -> tuple[CapMention, ...]:
        """Rebuild scope-tagged mentions from a persisted clause.

        Prefer re-parsing the stored text (which preserves sentence offsets);
        fall back to the persisted scope/ratio tuples for very old rows.
        """
        if getattr(prior, "cap_scopes", ()):
            analysis = extract_cap_analysis(
                prior.text,
                clause_type=prior.clause_type,
            )
            if analysis.mentions:
                return analysis.mentions
            scopes = list(prior.cap_scopes or ())
            ratios = list(prior.tier_ratios or ([prior.cap_ratio] if prior.cap_ratio is not None else []))
            rebuilt: list[CapMention] = []
            for idx, ratio in enumerate(ratios):
                scope = scopes[idx] if idx < len(scopes) else SCOPE_UNKNOWN
                rebuilt.append(
                    CapMention(
                        ratio=float(ratio),
                        scope_label=scope,
                        char_start=0,
                        char_end=0,
                        sentence_start=0,
                        sentence_end=len(prior.text),
                        sentence_text=prior.text,
                    )
                )
            return tuple(rebuilt)
        return ()

    @staticmethod
    def _sentence_evidence(
        clause: ClauseRecord,
        mention: CapMention,
    ) -> dict[str, object]:
        """Map body-relative sentence offsets back to document-level coordinates."""
        body_char_base = clause.body_char_start
        sentence_char_start = body_char_base + mention.sentence_start
        sentence_char_end = body_char_base + mention.sentence_end
        # Byte offsets are computed from the original clause span when the body
        # is ASCII-aligned; otherwise we conservatively anchor to clause bytes.
        sentence_byte_start = clause.byte_start
        sentence_byte_end = clause.byte_end
        try:
            prefix = clause.text[: mention.sentence_start].encode("utf-8")
            full = clause.text[: mention.sentence_end].encode("utf-8")
            sentence_byte_start = clause.byte_start + len(prefix)
            sentence_byte_end = clause.byte_start + len(full)
        except (UnicodeError, AttributeError):
            pass
        return {
            "sentence_text": mention.sentence_text,
            "sentence_char_start": sentence_char_start,
            "sentence_char_end": sentence_char_end,
            "sentence_byte_start": sentence_byte_start,
            "sentence_byte_end": sentence_byte_end,
        }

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
        supersedes_clause_id: str | None = None,
    ) -> CommittedClause:
        analysis = self._require_analysis(profile)
        tier_ratios = (
            tuple(tier.ratio for tier in analysis.tiers)
            if analysis is not None
            else tuple(profile.tier_ratios)
        )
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
            cap_scopes=profile.cap_scopes,
            tier_ratios=tier_ratios,
            is_tiered=profile.is_tiered,
            supersedes_clause_id=supersedes_clause_id,
        )
