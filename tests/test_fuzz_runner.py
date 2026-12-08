from __future__ import annotations

import unittest

from contract_clause_stream.fuzz_runner import ContractFuzzRunner


class TestFuzzRunner(unittest.TestCase):
    def test_whole_one_byte_and_random_cut_equivalence_bilingual_stream(self) -> None:
        runner = ContractFuzzRunner()
        payload = (
            b"\xef\xbb\xbf"
            + (
                '[[CLAUSE id="C-1" type="definition"]]第1条 定义：引述 \\[\\[ANNEX\\]\\] 与 [Ref](r)。[[/CLAUSE]]\n'
                '[[CLAUSE id="C-2" type="liability_cap" note="cap [80%]]"]]累计赔偿上限不超过合同总额的80%，不承担间接损失。[[/CLAUSE]]\n'
                '[[CLAUSE id="C-3" type="indemnity"]]违约时承担无限连带责任，包含一切间接损失。[[/CLAUSE]]\n'
            ).encode("utf-8")
        )
        report = runner.verify_chunk_split_equivalence(payload, seed=101, random_trials=4)
        self.assertTrue(report.all_equivalent, report.mismatches)
        self.assertEqual(report.clause_count, 3)
        self.assertEqual(report.quarantine_count, 1)

    def test_malformed_utf8_split_equivalence(self) -> None:
        runner = ContractFuzzRunner()
        payload = b'[[CLAUSE id="M-1" type="notice"]]Bad \xff\xfe bytes ' + "中文".encode("utf-8")[:2] + b"[[/CLAUSE]]"
        report = runner.verify_chunk_split_equivalence(payload, seed=202, random_trials=3)
        self.assertTrue(report.all_equivalent, report.mismatches)
        self.assertGreaterEqual(report.quarantine_count, 2)

    def test_adversarial_fuzz_suite_zero_crashes_all_equivalent(self) -> None:
        runner = ContractFuzzRunner()
        suite = runner.run_adversarial_fuzz(seed=202611, cases=18)
        self.assertEqual(suite.cases_run, 18)
        self.assertEqual(suite.unhandled_exceptions, 0)
        self.assertTrue(suite.all_equivalent)
        self.assertGreater(suite.total_quarantined, 0)
        self.assertIn("LIABILITY_CLASH", suite.error_code_counts)
        self.assertIn("MALFORMED_UTF8", suite.error_code_counts)
        self.assertIn("DEPTH_EXCEEDED", suite.error_code_counts)

    def test_adversarial_fuzz_covers_unclosed_tag_and_eof_truncation(self) -> None:
        runner = ContractFuzzRunner()
        suite = runner.run_adversarial_fuzz(seed=77, cases=10)
        self.assertIn("UNCLOSED_TAG", suite.error_code_counts)
        self.assertIn("UNCLOSED_TAG_OVERFLOW", suite.error_code_counts)
        self.assertIn("EOF_TRUNCATED_CLAUSE", suite.error_code_counts)
        self.assertIn("TAG_MISMATCH", suite.error_code_counts)

    def test_scale_benchmark_measures_latency_and_bounded_memory(self) -> None:
        runner = ContractFuzzRunner()
        bench = runner.run_scale_benchmark(items=400, chunk_size=73)
        self.assertEqual(bench.clauses_processed, 400)
        self.assertGreater(bench.chunks_processed, 100)
        self.assertGreater(bench.early_emitted, 200)
        self.assertGreater(bench.quarantined_clashes, 20)
        self.assertGreater(bench.p95_chunk_us, 0.0)
        self.assertGreater(bench.peak_memory_bytes, 0)
        self.assertLess(bench.bytes_per_clause_overhead, 20000.0)

    def test_benchmark_validation_rejects_non_positive_arguments(self) -> None:
        runner = ContractFuzzRunner()
        with self.assertRaises(ValueError):
            runner.run_scale_benchmark(items=0)
        with self.assertRaises(ValueError):
            runner.run_scale_benchmark(items=10, chunk_size=0)


if __name__ == "__main__":
    unittest.main()
