from __future__ import annotations

import unittest

from contract_clause_stream.clause_intake import (
    BackpressureState,
    BufferOverflowError,
    IntakeConfig,
    IntakeSessionManager,
    SessionClosedError,
    SessionLimitError,
    SessionNotFoundError,
    SessionStatus,
)


class TestClauseIntake(unittest.TestCase):
    def test_open_push_and_drain_lifecycle(self) -> None:
        mgr = IntakeSessionManager(IntakeConfig(max_buffer_bytes=128))
        metrics = mgr.open_session("DKT-1", "rb-1")
        self.assertEqual(metrics.status, SessionStatus.OPEN)

        sig1 = mgr.push_chunk("DKT-1", b"clause-body-1")
        self.assertEqual(sig1.state, BackpressureState.NORMAL)
        sig2 = mgr.push_chunk("DKT-1", b"clause-body-2", eof=True)
        self.assertEqual(sig2.buffered_bytes, 26)

        chunks, after = mgr.drain_chunks("DKT-1")
        self.assertEqual(len(chunks), 2)
        self.assertEqual([c.seq for c in chunks], [1, 2])
        self.assertTrue(chunks[-1].eof)
        self.assertEqual(after.buffered_bytes, 0)
        self.assertEqual(mgr.get_metrics("DKT-1").status, SessionStatus.CLOSED)

    def test_backpressure_watermark_hysteresis(self) -> None:
        mgr = IntakeSessionManager(
            IntakeConfig(
                max_buffer_bytes=100,
                high_watermark_ratio=0.8,
                low_watermark_ratio=0.4,
            )
        )
        mgr.open_session("DKT-BP", "rb-1")
        mgr.push_chunk("DKT-BP", b"a" * 50)
        sig_high = mgr.push_chunk("DKT-BP", b"b" * 35)
        self.assertEqual(sig_high.state, BackpressureState.HIGH_WATER)
        self.assertTrue(sig_high.should_pause_producer)
        self.assertEqual(mgr.get_metrics("DKT-BP").status, SessionStatus.PAUSED)

        # Drain only 20 bytes -> 65 left (still above low watermark 40), stays HIGH_WATER.
        mgr.push_chunk("DKT-BP", b"c" * 10)
        drained, sig_mid = mgr.drain_chunks("DKT-BP", max_bytes=55)
        self.assertEqual(len(drained), 1)
        self.assertEqual(sig_mid.buffered_bytes, 45)
        self.assertEqual(sig_mid.state, BackpressureState.HIGH_WATER)

        # Drain remaining -> drops below low watermark -> NORMAL & OPEN.
        _, sig_low = mgr.drain_chunks("DKT-BP")
        self.assertEqual(sig_low.state, BackpressureState.NORMAL)
        self.assertFalse(sig_low.should_pause_producer)
        self.assertEqual(mgr.get_metrics("DKT-BP").status, SessionStatus.OPEN)

    def test_buffer_overflow_rejects_oversized_chunk(self) -> None:
        mgr = IntakeSessionManager(IntakeConfig(max_buffer_bytes=32))
        mgr.open_session("DKT-OVF", "rb-1")
        mgr.push_chunk("DKT-OVF", b"x" * 20)
        with self.assertRaises(BufferOverflowError):
            mgr.push_chunk("DKT-OVF", b"y" * 20)
        m = mgr.get_metrics("DKT-OVF")
        self.assertEqual(m.chunks_rejected, 1)
        self.assertEqual(m.backpressure, BackpressureState.SATURATED)

    def test_session_capacity_limit_and_reuse_after_close(self) -> None:
        mgr = IntakeSessionManager(IntakeConfig(max_active_sessions=2))
        mgr.open_session("DKT-A", "rb-1")
        mgr.open_session("DKT-B", "rb-1")
        with self.assertRaises(SessionLimitError):
            mgr.open_session("DKT-C", "rb-1")
        mgr.close_session("DKT-A")
        metrics_c = mgr.open_session("DKT-C", "rb-1")
        self.assertEqual(metrics_c.docket_id, "DKT-C")

    def test_recall_clears_buffer_and_blocks_future_pushes(self) -> None:
        mgr = IntakeSessionManager(IntakeConfig(max_buffer_bytes=128))
        mgr.open_session("DKT-REC", "rb-1")
        mgr.push_chunk("DKT-REC", b"pending")
        recalled = mgr.recall_session("DKT-REC")
        self.assertEqual(recalled.status, SessionStatus.RECALLED)
        self.assertEqual(recalled.buffered_bytes, 0)
        with self.assertRaises(SessionClosedError):
            mgr.push_chunk("DKT-REC", b"more")

    def test_idempotency_key_dedupes_concurrent_identical_chunk(self) -> None:
        mgr = IntakeSessionManager(IntakeConfig(max_buffer_bytes=128))
        mgr.open_session("DKT-IDEM", "rb-1")
        sig1 = mgr.push_chunk("DKT-IDEM", b"same-shard", idempotency_key="shard-7")
        self.assertEqual(sig1.buffered_bytes, len(b"same-shard"))
        # Retrying the same shard with the same key is acknowledged but not enqueued.
        sig2 = mgr.push_chunk("DKT-IDEM", b"same-shard", idempotency_key="shard-7")
        self.assertEqual(sig2.buffered_bytes, len(b"same-shard"))
        chunks, _ = mgr.drain_chunks("DKT-IDEM")
        self.assertEqual(len(chunks), 1)
        metrics = mgr.get_metrics("DKT-IDEM")
        self.assertEqual(metrics.chunks_accepted, 1)
        self.assertEqual(metrics.duplicate_chunks, 1)
        # A distinct key with identical payload is a legitimate new chunk.
        mgr.push_chunk("DKT-IDEM", b"same-shard", idempotency_key="shard-8")
        chunks, _ = mgr.drain_chunks("DKT-IDEM")
        self.assertEqual(len(chunks), 1)

    def test_unknown_session_and_rulebook_rebind(self) -> None:
        mgr = IntakeSessionManager()
        with self.assertRaises(SessionNotFoundError):
            mgr.get_metrics("NO-SUCH")
        mgr.open_session("DKT-V", "rb-1")
        updated = mgr.bind_rulebook_version("DKT-V", "rb-2")
        self.assertEqual(updated.rulebook_version, "rb-2")
        summary = mgr.summary()
        self.assertEqual(summary["total_sessions"], 1)


if __name__ == "__main__":
    unittest.main()
