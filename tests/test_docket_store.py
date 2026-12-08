from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from contract_clause_stream.docket_store import (
    CommittedClause,
    DocketStatus,
    DocketStore,
    IdempotencyConflictError,
    QuarantineEntry,
    RevisionConflictError,
    RulebookNotFoundError,
    RulebookPolicy,
)


def _clause(uid: str, text: str, version: str = "rb-1") -> CommittedClause:
    return CommittedClause(
        clause_uid=uid,
        docket_id="DKT-ST",
        clause_id="C-1",
        clause_type="liability_cap",
        parent_clause_id=None,
        rulebook_version=version,
        char_start=0,
        char_end=len(text),
        byte_start=0,
        byte_end=len(text.encode("utf-8")),
        decision="COMMIT_CLEAN",
        cap_ratio=1.0,
        uncapped_indemnity=False,
        excludes_consequential=True,
        includes_consequential=False,
        text=text,
    )


class TestDocketStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="docket_store_test_")
        self.db_path = Path(self._tmp.name) / "dockets.sqlite3"
        self.store = DocketStore(self.db_path)
        self.store.register_rulebook(RulebookPolicy(rulebook_version="rb-1"), activate=True)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_sqlite_wal_mode_and_rulebook_activation(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        self.store.register_rulebook(
            RulebookPolicy(rulebook_version="rb-2", max_liability_cap_ratio=0.5),
            activate=True,
        )
        active = self.store.get_active_rulebook()
        self.assertEqual(active.rulebook_version, "rb-2")
        self.assertAlmostEqual(active.max_liability_cap_ratio, 0.5)
        with self.assertRaises(RulebookNotFoundError):
            self.store.get_rulebook("rb-missing")

    def test_optimistic_lock_revision_conflict_rejected(self) -> None:
        hdr = self.store.create_docket("DKT-ST", "Supply Agreement", "Acme Co.")
        self.assertEqual(hdr.revision, 1)
        updated = self.store.advance_checkpoint(
            "DKT-ST",
            expected_revision=1,
            last_byte_offset=120,
            last_char_offset=80,
        )
        self.assertEqual(updated.revision, 2)
        with self.assertRaises(RevisionConflictError):
            self.store.advance_checkpoint(
                "DKT-ST",
                expected_revision=1,
                last_byte_offset=200,
                last_char_offset=120,
            )

    def test_idempotent_clause_commit_and_content_conflict_detection(self) -> None:
        self.store.create_docket("DKT-ST", "Supply Agreement", "Acme Co.")
        c1 = _clause("DKT-ST:C-1:0", "Cap 100% of contract value")
        _, inserted_1 = self.store.commit_clause(c1)
        _, inserted_2 = self.store.commit_clause(c1)
        self.assertTrue(inserted_1)
        self.assertFalse(inserted_2)

        mutated = _clause("DKT-ST:C-1:0", "Cap 200% mutated text")
        with self.assertRaises(IdempotencyConflictError):
            self.store.commit_clause(mutated)

    def test_stale_clause_query_across_rulebook_upgrade(self) -> None:
        self.store.create_docket("DKT-ST", "Supply Agreement", "Acme Co.", rulebook_version="rb-1")
        self.store.commit_clause(_clause("DKT-ST:C-1:0", "Cap 100%", version="rb-1"))
        self.store.register_rulebook(RulebookPolicy(rulebook_version="rb-2"), activate=True)
        stale = self.store.find_stale_clauses("rb-2")
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0].clause_uid, "DKT-ST:C-1:0")
        changed = self.store.mark_clauses_quarantined(
            "DKT-ST",
            [stale[0].clause_uid],
            new_decision="QUARANTINE_STALE",
        )
        self.assertEqual(changed, 1)
        self.assertEqual(self.store.find_stale_clauses("rb-2"), [])

    def test_recall_docket_quarantines_clean_clauses(self) -> None:
        self.store.create_docket("DKT-ST", "M&A SPA", "Holdings Ltd.")
        self.store.commit_clause(_clause("DKT-ST:C-1:0", "Clause A"))
        hdr, affected = self.store.recall_docket("DKT-ST")
        self.assertEqual(hdr.status, DocketStatus.RECALLED)
        self.assertEqual(len(affected), 1)
        self.assertEqual(self.store.list_clauses("DKT-ST", include_quarantined=False), [])

    def test_quarantine_record_persistence_across_reopen(self) -> None:
        self.store.create_docket("DKT-ST", "Supply Agreement", "Acme Co.")
        entry = QuarantineEntry(
            record_id="Q-abc123",
            docket_id="DKT-ST",
            error_code="LIABILITY_CLASH",
            rulebook_version="rb-1",
            char_start=5,
            char_end=45,
            byte_start=5,
            byte_end=60,
            excerpt="unlimited indemnity",
            detail={"clause_id": "C-4"},
        )
        self.assertTrue(self.store.record_quarantine(entry))
        self.assertFalse(self.store.record_quarantine(entry))
        self.store.close()

        reopened = DocketStore(self.db_path)
        try:
            items = reopened.list_quarantine_records("DKT-ST")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].error_code, "LIABILITY_CLASH")
        finally:
            reopened.close()
        self.store = DocketStore(self.db_path)


if __name__ == "__main__":
    unittest.main()
