from __future__ import annotations

import unittest

from contract_clause_stream.docket_store import RulebookPolicy
from contract_clause_stream.flagged_spans import QuarantineErrorCode
from contract_clause_stream.liability_clash import (
    ArbitrationAction,
    BufferPolicy,
    ClashKind,
    LiabilityClashArbiter,
)
from contract_clause_stream.review_fsm import ClauseRecord, RiskAnnotation


def _make_clause(
    clause_id: str,
    clause_type: str,
    text: str,
    *,
    rulebook_version: str = "rb-2026.1",
    char_start: int = 0,
    risks: tuple[RiskAnnotation, ...] = (),
) -> ClauseRecord:
    return ClauseRecord(
        clause_uid=f"DKT-ARB:{clause_id}:{char_start}",
        docket_id="DKT-ARB",
        clause_id=clause_id,
        clause_type=clause_type,
        parent_clause_id=None,
        depth=1,
        rulebook_version=rulebook_version,
        char_start=char_start,
        char_end=char_start + len(text),
        byte_start=char_start,
        byte_end=char_start + len(text.encode("utf-8")),
        body_char_start=char_start,
        body_char_end=char_start + len(text),
        text=text,
        risk_annotations=risks,
    )


class TestLiabilityClash(unittest.TestCase):
    def test_early_emit_clean_informational_clause(self) -> None:
        policy = RulebookPolicy(rulebook_version="rb-2026.1")
        arbiter = LiabilityClashArbiter("DKT-ARB", policy)
        self.assertEqual(
            arbiter.classify_buffering("definition", "本协议所称产品指双方确认的设备。"),
            BufferPolicy.EARLY_EMIT_ELIGIBLE,
        )
        clause = _make_clause("C-01", "definition", "本协议所称产品指双方确认的设备。")
        decision = arbiter.arbitrate(clause)
        self.assertEqual(decision.action, ArbitrationAction.EARLY_EMIT)
        self.assertFalse(decision.is_quarantined)

    def test_uncapped_indemnity_clashes_with_prior_liability_cap(self) -> None:
        policy = RulebookPolicy(rulebook_version="rb-2026.1", max_liability_cap_ratio=1.0)
        arbiter = LiabilityClashArbiter("DKT-ARB", policy)

        cap_clause = _make_clause(
            "C-CAP",
            "liability_cap",
            "卖方累计赔偿上限不超过合同总额的100%，且不承担间接损失。",
            char_start=10,
        )
        d1 = arbiter.arbitrate(cap_clause)
        self.assertEqual(d1.action, ArbitrationAction.COMMIT_CLEAN)
        self.assertAlmostEqual(d1.profile.cap_ratio or 0.0, 1.0)

        indemnity_clause = _make_clause(
            "C-IND",
            "indemnity",
            "若标的侵权，卖方承担无限连带责任，并包含一切间接损失。",
            char_start=200,
        )
        d2 = arbiter.arbitrate(indemnity_clause)
        self.assertEqual(d2.action, ArbitrationAction.QUARANTINE_CLASH)
        self.assertEqual(d2.quarantine_code, QuarantineErrorCode.LIABILITY_CLASH)
        kinds = {e.clash_kind for e in d2.evidences}
        self.assertIn(ClashKind.UNCAPPED_VS_CAPPED_CLASH, kinds)
        self.assertIn(ClashKind.CONSEQUENTIAL_DAMAGES_CLASH, kinds)

    def test_different_scope_caps_do_not_raise_false_conflict(self) -> None:
        policy = RulebookPolicy(rulebook_version="rb-2026.1", max_liability_cap_ratio=1.0)
        arbiter = LiabilityClashArbiter("DKT-ARB", policy)
        d1 = arbiter.arbitrate(
            _make_clause(
                "C-1",
                "liability_cap",
                "Seller total aggregate liability shall not exceed 80% of Purchase Price.",
                char_start=0,
            )
        )
        self.assertEqual(d1.action, ArbitrationAction.COMMIT_CLEAN)
        # A tax-claims sub-cap governs a different scope: it must NOT be reported
        # as a contradiction against the aggregate cap.
        d2 = arbiter.arbitrate(
            _make_clause(
                "C-2",
                "warranty",
                "Tax indemnity cap shall be capped at 25% of Purchase Price.",
                char_start=100,
            )
        )
        self.assertEqual(d2.action, ArbitrationAction.COMMIT_CLEAN)
        self.assertNotIn(
            ClashKind.CAP_RATIO_CONTRADICTION,
            {e.clash_kind for e in d2.evidences},
        )

    def test_conflicting_cap_ratios_within_same_scope_still_quarantined(self) -> None:
        policy = RulebookPolicy(rulebook_version="rb-2026.1", max_liability_cap_ratio=1.0)
        arbiter = LiabilityClashArbiter("DKT-ARB", policy)
        arbiter.arbitrate(
            _make_clause(
                "C-1",
                "liability_cap",
                "Seller total aggregate liability shall not exceed 80% of Purchase Price.",
                char_start=0,
            )
        )
        d2 = arbiter.arbitrate(
            _make_clause(
                "C-2",
                "liability_cap",
                "In no event shall Seller total aggregate liability be limited to 25% of Purchase Price.",
                char_start=100,
            )
        )
        self.assertEqual(d2.action, ArbitrationAction.QUARANTINE_CLASH)
        kinds = {e.clash_kind for e in d2.evidences}
        self.assertIn(ClashKind.CAP_RATIO_CONTRADICTION, kinds)
        # Evidence must locate the exact original sentence.
        cap_evidence = next(e for e in d2.evidences if e.clash_kind == ClashKind.CAP_RATIO_CONTRADICTION)
        self.assertIsNotNone(cap_evidence.sentence_text)
        self.assertIn("25%", cap_evidence.sentence_text)
        self.assertIsNotNone(cap_evidence.sentence_char_start)
        self.assertEqual(cap_evidence.scope_label, "AGGREGATE")

    def test_cap_ceiling_violation_under_strict_rulebook(self) -> None:
        policy = RulebookPolicy(rulebook_version="rb-strict", max_liability_cap_ratio=0.5)
        arbiter = LiabilityClashArbiter("DKT-ARB", policy)
        decision = arbiter.arbitrate(
            _make_clause("C-HI", "liability_cap", "Liability capped at 90% of contract value.", rulebook_version="rb-strict")
        )
        self.assertEqual(decision.action, ArbitrationAction.QUARANTINE_CLASH)
        self.assertIn(ClashKind.CAP_CEILING_EXCEEDED, {e.clash_kind for e in decision.evidences})

    def test_self_contradictory_single_clause_quarantined(self) -> None:
        policy = RulebookPolicy(rulebook_version="rb-2026.1", allow_uncapped_indemnity=True)
        arbiter = LiabilityClashArbiter("DKT-ARB", policy)
        decision = arbiter.arbitrate(
            _make_clause(
                "C-SELF",
                "indemnity",
                "Seller grants unlimited liability while aggregate liability cap is 50% of contract value.",
            )
        )
        self.assertEqual(decision.action, ArbitrationAction.QUARANTINE_CLASH)
        self.assertIn(ClashKind.SELF_CONTRADICTORY_CLAUSE, {e.clash_kind for e in decision.evidences})

    def test_stale_rulebook_version_propagates_to_quarantine(self) -> None:
        policy = RulebookPolicy(rulebook_version="rb-2026.1")
        arbiter = LiabilityClashArbiter("DKT-ARB", policy)
        arbiter.notify_active_rulebook("rb-2026.2")
        clause = _make_clause("C-OLD", "definition", "常规定义条款", rulebook_version="rb-2026.1")
        decision = arbiter.arbitrate(clause)
        self.assertEqual(decision.action, ArbitrationAction.QUARANTINE_STALE)
        self.assertEqual(decision.quarantine_code, QuarantineErrorCode.STALE_RULEBOOK)
        self.assertEqual(decision.evidences[0].clash_kind, ClashKind.STALE_RULEBOOK_VERSION)


if __name__ == "__main__":
    unittest.main()
