from __future__ import annotations

import unittest

from contract_clause_stream.docket_store import RulebookPolicy
from contract_clause_stream.flagged_spans import QuarantineErrorCode
from contract_clause_stream.markup_lexer import MarkupLexer
from contract_clause_stream.review_fsm import FsmEventKind, FsmState, ReviewStateMachine
from contract_clause_stream.span_stitcher import SpanStitcher


def _run_fsm(text: str, policy: RulebookPolicy | None = None, step: int = 5):
    pol = policy or RulebookPolicy(rulebook_version="rb-fsm-1", max_nesting_depth=2)
    raw = text.encode("utf-8")
    stitcher = SpanStitcher()
    lexer = MarkupLexer()
    fsm = ReviewStateMachine("DKT-FSM", pol)
    events = []
    for idx in range(0, len(raw), step):
        part = raw[idx : idx + step]
        is_last = idx + step >= len(raw)
        dec = stitcher.feed(part, eof=is_last)
        toks = lexer.feed_chars(dec.chars, eof=is_last)
        events.extend(fsm.feed_tokens(toks))
        if is_last:
            events.extend(
                fsm.finalize(
                    eof_char_offset=stitcher.char_offset,
                    eof_byte_offset=stitcher.byte_offset,
                )
            )
    return fsm, events


class TestReviewFsm(unittest.TestCase):
    def test_nested_clause_and_risk_attachment(self) -> None:
        doc = (
            '[[CLAUSE id="P-1" type="liability_cap"]]主条款'
            '[[CLAUSE id="C-1.1" type="warranty"]]子条款'
            '[[RISK level="high" category="cap" note="review"]]高风险说明[[/RISK]]'
            "[[/CLAUSE]][[/CLAUSE]]"
        )
        fsm, events = _run_fsm(doc, step=3)
        clauses = [e.clause for e in events if e.kind == FsmEventKind.CLAUSE_COMPLETED and e.clause]
        self.assertEqual(len(clauses), 2)
        child, parent = clauses[0], clauses[1]
        self.assertEqual(child.clause_id, "C-1.1")
        self.assertEqual(child.parent_clause_id, "P-1")
        self.assertEqual(child.depth, 2)
        self.assertEqual(len(child.risk_annotations), 1)
        self.assertEqual(child.risk_annotations[0].level, "high")
        self.assertEqual(parent.clause_id, "P-1")
        self.assertIsNone(parent.parent_clause_id)
        self.assertEqual(fsm.state, FsmState.FINALIZED)

    def test_depth_cap_isolates_excess_nesting_without_corrupting_outer(self) -> None:
        pol = RulebookPolicy(rulebook_version="rb-d", max_nesting_depth=2)
        doc = (
            '[[CLAUSE id="L1" type="definition"]]'
            '[[CLAUSE id="L2" type="definition"]]'
            '[[CLAUSE id="L3" type="definition"]]overflow[[/CLAUSE]]'
            "[[/CLAUSE]][[/CLAUSE]]"
        )
        _, events = _run_fsm(doc, policy=pol, step=4)
        anomalies = [e.anomaly for e in events if e.kind == FsmEventKind.ANOMALY_FLAGGED and e.anomaly]
        clauses = [e.clause for e in events if e.kind == FsmEventKind.CLAUSE_COMPLETED and e.clause]
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0].error_code, QuarantineErrorCode.DEPTH_EXCEEDED)
        self.assertEqual([c.clause_id for c in clauses], ["L2", "L1"])

    def test_mismatched_close_unwinds_inner_risk_and_completes_clause(self) -> None:
        doc = '[[CLAUSE id="C-1" type="notice"]]主体[[RISK level="medium"]]未闭合风险[[/CLAUSE]]'
        _, events = _run_fsm(doc, step=2)
        anomalies = [e.anomaly for e in events if e.kind == FsmEventKind.ANOMALY_FLAGGED and e.anomaly]
        clauses = [e.clause for e in events if e.kind == FsmEventKind.CLAUSE_COMPLETED and e.clause]
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0].error_code, QuarantineErrorCode.TAG_MISMATCH)
        self.assertTrue(anomalies[0].has_matching_ancestor)
        self.assertEqual(len(clauses), 1)
        self.assertEqual(clauses[0].clause_id, "C-1")

    def test_stray_close_tag_without_open_frame_flagged(self) -> None:
        doc = "纯文本[[/CLAUSE]][[/RISK]]结尾"
        _, events = _run_fsm(doc, step=2)
        anomalies = [e.anomaly for e in events if e.kind == FsmEventKind.ANOMALY_FLAGGED and e.anomaly]
        self.assertEqual(len(anomalies), 2)
        self.assertTrue(all(a.error_code == QuarantineErrorCode.TAG_MISMATCH for a in anomalies))
        self.assertTrue(all(not a.has_matching_ancestor for a in anomalies))

    def test_eof_truncation_flushes_all_open_frames(self) -> None:
        doc = '[[CLAUSE id="TRUNC-1" type="indemnity"]]未结束的赔偿条款'
        _, events = _run_fsm(doc, step=3)
        anomalies = [e.anomaly for e in events if e.kind == FsmEventKind.ANOMALY_FLAGGED and e.anomaly]
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0].error_code, QuarantineErrorCode.EOF_TRUNCATED_CLAUSE)
        self.assertEqual(anomalies[0].char_start, 0)
        self.assertEqual(anomalies[0].char_end, len(doc))

    def test_rulebook_rebind_updates_emitted_clause_version(self) -> None:
        pol1 = RulebookPolicy(rulebook_version="rb-1")
        pol2 = RulebookPolicy(rulebook_version="rb-2")
        fsm = ReviewStateMachine("DKT-RB", pol1)
        stitcher = SpanStitcher()
        lexer = MarkupLexer()
        toks1 = lexer.feed_chars(stitcher.feed(b'[[CLAUSE id="A" type="notice"]]a[[/CLAUSE]]').chars)
        ev1 = fsm.feed_tokens(toks1)
        fsm.rebind_policy(pol2)
        toks2 = lexer.feed_chars(stitcher.feed(b'[[CLAUSE id="B" type="notice"]]b[[/CLAUSE]]', eof=True).chars, eof=True)
        ev2 = fsm.feed_tokens(toks2)
        c1 = [e.clause for e in ev1 if e.clause][0]
        c2 = [e.clause for e in ev2 if e.clause][0]
        self.assertEqual(c1.rulebook_version, "rb-1")
        self.assertEqual(c2.rulebook_version, "rb-2")


if __name__ == "__main__":
    unittest.main()
