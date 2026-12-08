from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from contract_clause_stream.docket_store.contracts import RulebookPolicy
from contract_clause_stream.runtime import ContractReviewPipeline, PipelineConfig


class TestSupersessionAndScopeE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e2e_supersession_")
        self.pipeline = ContractReviewPipeline(PipelineConfig(data_dir=Path(self._tmp.name)))
        self.pipeline.register_rulebook(
            RulebookPolicy(rulebook_version="rb-strict-50", max_liability_cap_ratio=0.5),
            activate=True,
            isolate_stale=False,
        )

    def tearDown(self) -> None:
        self.pipeline.close()
        self._tmp.cleanup()

    def _open(self, docket_id: str) -> None:
        self.pipeline.create_docket(
            docket_id,
            f"contract-{docket_id}",
            "counterparty",
            rulebook_version="rb-strict-50",
        )

    def _feed(self, docket_id: str, text: str, *, eof: bool = False) -> dict:
        return self.pipeline.feed_chunk(docket_id, text.encode("utf-8"), eof=eof)

    def test_late_supplement_replaces_old_clause_and_purges_lapsed_conclusion(self) -> None:
        self._open("DKT-SUP-1")

        # Original clause: uncapped indemnity -> LIABILITY_CLASH quarantine.
        self._feed(
            "DKT-SUP-1",
            '[[CLAUSE id="C-04" type="indemnity"]]卖方承担无限连带责任，包含一切间接损失。[[/CLAUSE]]',
        )
        summary_before = self.pipeline.get_docket_clauses("DKT-SUP-1")
        self.assertEqual(summary_before["counts"]["quarantined_clauses"], 1)
        clash_before = [
            q for q in summary_before["flagged_spans"] if q["error_code"] == "LIABILITY_CLASH"
        ]
        self.assertEqual(len(clash_before), 1)

        # Late supplemental agreement (arrives at the very end) replacing C-04
        # with a compliant capped indemnity.
        result = self._feed(
            "DKT-SUP-1",
            '[[CLAUSE id="C-04-SUP" type="indemnity" supersedes="C-04"]]'
            "补充协议：本条款取代原C-04，卖方累计赔偿上限不超过合同总额的50%。"
            "[[/CLAUSE]]",
            eof=True,
        )
        supersession = result["new_clauses"][0]["supersession"]
        self.assertTrue(supersession["replaced_anything"])
        self.assertEqual(len(supersession["superseded_uids"]), 1)
        self.assertEqual(len(supersession["removed_quarantine_record_ids"]), 1)

        summary_after = self.pipeline.get_docket_clauses("DKT-SUP-1")
        # The stale clash conclusion must no longer appear in the case file.
        self.assertEqual(
            [q["error_code"] for q in summary_after["flagged_spans"]],
            [],
        )
        # The old clause is retired into the superseded ledger and the
        # supplement remains clean; lapsed conclusions are never shown as active.
        superseded = [
            (c["clause_id"], c["decision"])
            for c in summary_after["superseded_clauses"]
        ]
        self.assertIn(("C-04", "SUPERSEDED"), superseded)
        self.assertEqual(summary_after["quarantined_clauses"], [])
        clean_ids = [c["clause_id"] for c in summary_after["clean_clauses"]]
        self.assertIn("C-04-SUP", clean_ids)
        self.assertNotIn("C-04", clean_ids)

    def test_supplement_without_attribute_matches_same_clause_id(self) -> None:
        self._open("DKT-SUP-2")
        self._feed(
            "DKT-SUP-2",
            '[[CLAUSE id="C-08" type="liability_cap"]]累计赔偿上限不超过合同总额的50%。[[/CLAUSE]]',
        )
        result = self._feed(
            "DKT-SUP-2",
            '[[CLAUSE id="C-08" type="liability_cap"]]'
            "补充约定：原第8条同时废止，累计赔偿上限调整为不超过合同总额的40%。"
            "[[/CLAUSE]]",
            eof=True,
        )
        supersession = result["new_clauses"][0]["supersession"]
        self.assertTrue(supersession["replaced_anything"])
        summary = self.pipeline.get_docket_clauses("DKT-SUP-2")
        decisions = [
            (c["clause_id"], c["decision"]) for c in summary["superseded_clauses"]
        ]
        self.assertIn(("C-08", "SUPERSEDED"), decisions)

    def test_distinct_scope_caps_coexist_without_false_conflict(self) -> None:
        self._open("DKT-SCOPE-1")
        self._feed(
            "DKT-SCOPE-1",
            '[[CLAUSE id="CAP-1" type="liability_cap"]]'
            "在任何情况下，卖方累计赔偿上限不超过合同总额的50%。"
            "[[/CLAUSE]]",
        )
        result = self._feed(
            "DKT-SCOPE-1",
            '[[CLAUSE id="CAP-2" type="warranty"]]'
            "税务赔偿责任上限不超过合同总额的25%。"
            "[[/CLAUSE]]",
            eof=True,
        )
        clash_kinds = [
            e["clash_kind"]
            for entry in result["new_clauses"]
            for e in entry["arbitration"]["evidences"]
        ]
        self.assertNotIn("CAP_RATIO_CONTRADICTION", clash_kinds)
        summary = self.pipeline.get_docket_clauses("DKT-SCOPE-1")
        self.assertEqual(summary["counts"]["clean_clauses"], 2)

    def test_tiered_liquidated_damages_flags_only_over_limit_rung(self) -> None:
        self._open("DKT-TIER-1")
        # Rulebook ceiling 50%: the 90% fundamental-breach rung must be caught
        # even though the first (10%) rung is compliant.
        result = self._feed(
            "DKT-TIER-1",
            '[[CLAUSE id="LD-1" type="liquidated_damages"]]'
            "一般违约的，违约金不超过合同总额的10%；"
            "根本违约的，违约金不超过合同总额的90%。"
            "[[/CLAUSE]]",
            eof=True,
        )
        kinds = [
            e["clash_kind"]
            for entry in result["new_clauses"]
            for e in entry["arbitration"]["evidences"]
        ]
        self.assertIn("TIER_CAP_CEILING_EXCEEDED", kinds)
        evidence = result["new_clauses"][0]["arbitration"]["evidences"][-1]
        # Sentence-level localization back to the original sentence.
        self.assertIn("90%", evidence["sentence_text"])
        self.assertEqual(evidence["tier_label"], "FUNDAMENTAL_BREACH")
        self.assertIsNotNone(evidence["sentence_char_start"])


if __name__ == "__main__":
    unittest.main()
