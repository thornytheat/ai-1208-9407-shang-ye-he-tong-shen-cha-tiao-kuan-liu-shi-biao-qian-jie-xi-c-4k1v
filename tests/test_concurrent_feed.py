from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from contract_clause_stream.runtime import ContractReviewPipeline, PipelineConfig


class TestConcurrentIdempotentFeed(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e2e_concurrent_")
        self.pipeline = ContractReviewPipeline(PipelineConfig(data_dir=Path(self._tmp.name)))

    def tearDown(self) -> None:
        self.pipeline.close()
        self._tmp.cleanup()

    def test_concurrent_identical_chunk_retries_dedup_commit_and_quarantine(self) -> None:
        docket_id = "DKT-CONC-1"
        self.pipeline.create_docket(docket_id, "采购主协议", "供应商并发")

        chunk = (
            '[[CLAUSE id="C-1" type="liability_cap"]]累计赔偿上限不超过合同总额的100%，不承担间接损失。[[/CLAUSE]]'
            '[[CLAUSE id="C-2" type="indemnity"]]卖方承担无限连带责任并包含一切间接损失。[[/CLAUSE]]'
        ).encode("utf-8")

        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(8)

        def worker() -> None:
            try:
                barrier.wait()
                # Every worker retries the exact same chunk (same shard retry).
                out = self.pipeline.feed_chunk(docket_id, chunk, eof=False)
                results.append(out)
            except Exception as exc:  # pragma: no cover - surfaced via assertion
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        summary = self.pipeline.get_docket_clauses(docket_id)
        # Exactly two distinct clauses regardless of how many retries ran.
        self.assertEqual(summary["counts"]["clean_clauses"], 1)
        self.assertEqual(summary["counts"]["quarantined_clauses"], 1)
        # Exactly one liability-clash quarantine record (no duplicate alerts).
        clash_records = [
            q for q in summary["flagged_spans"] if q["error_code"] == "LIABILITY_CLASH"
        ]
        self.assertEqual(len(clash_records), 1)

        # The store itself must hold no duplicate clause uids.
        all_clauses = self.pipeline.store.list_clauses(docket_id, include_quarantined=True)
        uids = [c.clause_uid for c in all_clauses]
        self.assertEqual(len(uids), len(set(uids)))


if __name__ == "__main__":
    unittest.main()
