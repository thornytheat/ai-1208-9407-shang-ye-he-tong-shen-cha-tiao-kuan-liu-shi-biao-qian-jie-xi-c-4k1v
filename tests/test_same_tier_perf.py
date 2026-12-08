from __future__ import annotations

import time
import unittest

from contract_clause_stream.docket_store.contracts import RulebookPolicy
from contract_clause_stream.liability_clash.service import LiabilityClashArbiter
from contract_clause_stream.review_fsm.contracts import ClauseRecord


def _make_same_tier_clause(index: int) -> ClauseRecord:
    text = (
        f"Seller total aggregate liability shall not exceed 100% "
        f"of contract value clause {index}."
    )
    return ClauseRecord(
        clause_uid=f"DKT-LIN:C-{index}:{index * 100}",
        docket_id="DKT-LIN",
        clause_id=f"C-{index}",
        clause_type="liability_cap",
        parent_clause_id=None,
        depth=1,
        rulebook_version="rb-bench-1",
        char_start=index * 100,
        char_end=index * 100 + len(text),
        byte_start=index * 100,
        byte_end=index * 100 + len(text.encode("utf-8")),
        body_char_start=index * 100,
        body_char_end=index * 100 + len(text),
        text=text,
    )


class TestSameTierLinearScaling(unittest.TestCase):
    def _arbitrate_many(self, count: int) -> tuple[int, float]:
        policy = RulebookPolicy(rulebook_version="rb-bench-1", max_liability_cap_ratio=1.0)
        arbiter = LiabilityClashArbiter("DKT-LIN", policy)
        start = time.perf_counter()
        quarantined = 0
        for i in range(count):
            decision = arbiter.arbitrate(_make_same_tier_clause(i))
            if decision.is_quarantined:
                quarantined += 1
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return quarantined, elapsed_ms

    def test_same_tier_clauses_are_clean_and_linear(self) -> None:
        # Doubling the same-tier workload must roughly double (not quadruple)
        # the work, proving the scope-index arbitration is O(n) rather than O(n^2).
        q_small, t_small = self._arbitrate_many(800)
        q_large, t_large = self._arbitrate_many(1600)
        self.assertEqual((q_small, q_large), (0, 0))
        # A quadratic implementation would show a ratio near 4x; allow generous
        # headroom for CI scheduling noise while still catching O(n^2) regressions.
        ratio = t_large / max(t_small, 1e-6)
        self.assertLess(ratio, 3.0, f"scaling ratio {ratio:.2f} suggests super-linear work")


if __name__ == "__main__":
    unittest.main()
