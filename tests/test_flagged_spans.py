from __future__ import annotations

import unittest

from contract_clause_stream.docket_store import CommittedClause
from contract_clause_stream.flagged_spans import (
    FlaggedSpanIsolator,
    QuarantineConfig,
    QuarantineErrorCode,
    QuarantineSeverity,
    ResyncAction,
)


def _sample_clause(clause_id: str, version: str, char_start: int) -> CommittedClause:
    return CommittedClause(
        clause_uid=f"DKT-F:{clause_id}:{char_start}",
        docket_id="DKT-F",
        clause_id=clause_id,
        clause_type="liability_cap",
        parent_clause_id=None,
        rulebook_version=version,
        char_start=char_start,
        char_end=char_start + 20,
        byte_start=char_start,
        byte_end=char_start + 20,
        decision="COMMIT_CLEAN",
        cap_ratio=0.8,
        uncapped_indemnity=False,
        excludes_consequential=False,
        includes_consequential=False,
        text="Liability cap clause text",
    )


class TestFlaggedSpans(unittest.TestCase):
    def test_isolate_and_deduplicate_same_span(self) -> None:
        isolator = FlaggedSpanIsolator()
        r1, is_new_1 = isolator.isolate(
            docket_id="DKT-1",
            error_code=QuarantineErrorCode.UNCLOSED_TAG,
            rulebook_version="rb-1",
            char_start=10,
            char_end=25,
            byte_start=10,
            byte_end=25,
            excerpt="[[CLAUSE id=\"x\"",
        )
        r2, is_new_2 = isolator.isolate(
            docket_id="DKT-1",
            error_code=QuarantineErrorCode.UNCLOSED_TAG,
            rulebook_version="rb-1",
            char_start=10,
            char_end=25,
            byte_start=10,
            byte_end=25,
            excerpt="[[CLAUSE id=\"x\"",
        )
        self.assertTrue(is_new_1)
        self.assertFalse(is_new_2)
        self.assertEqual(r1.record_id, r2.record_id)
        self.assertEqual(len(isolator.list_records("DKT-1")), 1)

    def test_resync_directive_distinguishes_ancestor_mismatch(self) -> None:
        isolator = FlaggedSpanIsolator()
        d_stray = isolator.compute_resync_action(
            QuarantineErrorCode.TAG_MISMATCH,
            has_matching_ancestor=False,
        )
        d_ancestor = isolator.compute_resync_action(
            QuarantineErrorCode.TAG_MISMATCH,
            has_matching_ancestor=True,
        )
        self.assertEqual(d_stray.action, ResyncAction.DISCARD_UNEXPECTED_CLOSE)
        self.assertEqual(d_ancestor.action, ResyncAction.POP_MISMATCHED_FRAME)

    def test_bounded_ledger_evicts_oldest_and_tracks_overflow(self) -> None:
        isolator = FlaggedSpanIsolator(QuarantineConfig(max_records_per_docket=3, excerpt_max_chars=32))
        for i in range(5):
            isolator.isolate(
                docket_id="DKT-RING",
                error_code=QuarantineErrorCode.INVALID_ATTRIBUTE,
                rulebook_version="rb-1",
                char_start=i * 10,
                char_end=i * 10 + 5,
                byte_start=i * 10,
                byte_end=i * 10 + 5,
                excerpt="x" * 60,
            )
        recs = isolator.list_records("DKT-RING")
        self.assertEqual(len(recs), 3)
        self.assertEqual([r.char_start for r in recs], [20, 30, 40])
        self.assertTrue(all(len(r.excerpt) <= 32 for r in recs))
        self.assertEqual(isolator.stats("DKT-RING")["overflow_dropped"], 2)

    def test_isolate_stale_clauses_filters_only_outdated_versions(self) -> None:
        isolator = FlaggedSpanIsolator()
        clauses = [
            _sample_clause("C-1", "rb-1", 0),
            _sample_clause("C-2", "rb-2", 40),
        ]
        created = isolator.isolate_stale_clauses(clauses, active_rulebook_version="rb-2")
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].error_code, QuarantineErrorCode.STALE_RULEBOOK)
        self.assertEqual(created[0].detail["clause_id"], "C-1")

    def test_isolate_recalled_clauses_marks_critical_halt(self) -> None:
        isolator = FlaggedSpanIsolator()
        clauses = [_sample_clause("C-1", "rb-1", 0), _sample_clause("C-2", "rb-1", 50)]
        created = isolator.isolate_recalled_clauses(
            "DKT-F",
            clauses,
            rulebook_version="rb-1",
            reason="legal_hold",
        )
        self.assertEqual(len(created), 2)
        self.assertTrue(all(r.severity == QuarantineSeverity.CRITICAL for r in created))
        self.assertTrue(all(r.resync_action == ResyncAction.HALT_DOCKET for r in created))

    def test_to_storage_entry_preserves_offsets_and_metadata(self) -> None:
        isolator = FlaggedSpanIsolator()
        rec, _ = isolator.isolate(
            docket_id="DKT-S",
            error_code=QuarantineErrorCode.LIABILITY_CLASH,
            rulebook_version="rb-1",
            char_start=12,
            char_end=88,
            byte_start=18,
            byte_end=142,
            excerpt="conflicting indemnity sentence",
            detail={"clause_id": "C-04"},
        )
        entry = rec.to_storage_entry()
        self.assertEqual(entry.record_id, rec.record_id)
        self.assertEqual(entry.byte_start, 18)
        self.assertEqual(entry.byte_end, 142)
        self.assertEqual(entry.detail["severity"], "CRITICAL")


if __name__ == "__main__":
    unittest.main()
