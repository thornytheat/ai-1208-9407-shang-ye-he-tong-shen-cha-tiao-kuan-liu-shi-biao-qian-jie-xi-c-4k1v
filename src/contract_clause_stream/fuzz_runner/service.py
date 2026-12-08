from __future__ import annotations

import random
import time
import tracemalloc

from ..clause_intake.contracts import IntakeConfig
from ..clause_intake.service import IntakeSessionManager
from ..docket_store.contracts import RulebookPolicy
from ..flagged_spans.contracts import QuarantineErrorCode
from ..flagged_spans.service import FlaggedSpanIsolator
from ..liability_clash.contracts import ArbitrationAction
from ..liability_clash.service import LiabilityClashArbiter
from ..markup_lexer.contracts import LexerConfig, coalesce_tokens
from ..markup_lexer.service import MarkupLexer
from ..review_fsm.contracts import FsmEventKind
from ..review_fsm.service import ReviewStateMachine
from ..span_stitcher.service import SpanStitcher
from .contracts import (
    BenchmarkReport,
    CanonicalStreamOutcome,
    EquivalenceReport,
    FuzzCaseResult,
    FuzzSuiteReport,
)


class ContractFuzzRunner:
    """Chunk-split equivalence verifier, adversarial markup fuzzer, and scale benchmarker."""

    def __init__(
        self,
        *,
        policy: RulebookPolicy | None = None,
        lexer_config: LexerConfig | None = None,
    ) -> None:
        self._policy = policy or RulebookPolicy(rulebook_version="rb-fuzz-1")
        self._policy.validate()
        self._lexer_config = lexer_config or LexerConfig(max_tag_chars=256, max_attr_count=12)
        self._lexer_config.validate()

    def execute_chunked_stream(
        self,
        payload: bytes,
        chunk_sizes: list[int],
        *,
        strategy: str,
        policy: RulebookPolicy | None = None,
    ) -> CanonicalStreamOutcome:
        active_policy = policy or self._policy
        docket_id = "DKT-EQ-CHECK"
        intake = IntakeSessionManager(
            IntakeConfig(max_buffer_bytes=max(4096, len(payload) + 64))
        )
        intake.open_session(docket_id, active_policy.rulebook_version)
        stitcher = SpanStitcher(strip_bom=True)
        lexer = MarkupLexer(self._lexer_config)
        fsm = ReviewStateMachine(docket_id, active_policy)
        arbiter = LiabilityClashArbiter(docket_id, active_policy)
        isolator = FlaggedSpanIsolator()

        slices = self._slice_payload(payload, chunk_sizes)
        all_tokens = []
        all_clauses = []
        all_decisions = []

        for idx, part in enumerate(slices):
            is_last = idx == len(slices) - 1
            intake.push_chunk(docket_id, part, eof=is_last)
            envelopes, _ = intake.drain_chunks(docket_id)
            for env in envelopes:
                decoded = stitcher.feed(env.payload, eof=env.eof)
                for issue in decoded.issues:
                    isolator.isolate(
                        docket_id=docket_id,
                        error_code=QuarantineErrorCode.MALFORMED_UTF8,
                        rulebook_version=active_policy.rulebook_version,
                        char_start=issue.char_offset,
                        char_end=issue.char_offset + 1,
                        byte_start=issue.byte_start,
                        byte_end=issue.byte_end,
                        excerpt=issue.raw_hex,
                        detail={"message": issue.message},
                    )
                tokens = lexer.feed_chars(decoded.chars, eof=env.eof)
                all_tokens.extend(tokens)
                events = fsm.feed_tokens(tokens)
                if env.eof:
                    events.extend(
                        fsm.finalize(
                            eof_char_offset=stitcher.char_offset,
                            eof_byte_offset=stitcher.byte_offset,
                        )
                    )
                for event in events:
                    if event.kind == FsmEventKind.ANOMALY_FLAGGED and event.anomaly is not None:
                        isolator.isolate(
                            docket_id=docket_id,
                            error_code=event.anomaly.error_code,
                            rulebook_version=event.rulebook_version,
                            char_start=event.anomaly.char_start,
                            char_end=event.anomaly.char_end,
                            byte_start=event.anomaly.byte_start,
                            byte_end=event.anomaly.byte_end,
                            excerpt=event.anomaly.excerpt,
                            detail=event.anomaly.detail,
                            has_matching_ancestor=event.anomaly.has_matching_ancestor,
                        )
                    elif event.kind == FsmEventKind.CLAUSE_COMPLETED and event.clause is not None:
                        all_clauses.append(event.clause)
                        decision = arbiter.arbitrate(event.clause)
                        all_decisions.append(decision)
                        if decision.is_quarantined and decision.quarantine_code is not None:
                            isolator.isolate(
                                docket_id=docket_id,
                                error_code=decision.quarantine_code,
                                rulebook_version=event.clause.rulebook_version,
                                char_start=event.clause.char_start,
                                char_end=event.clause.char_end,
                                byte_start=event.clause.byte_start,
                                byte_end=event.clause.byte_end,
                                excerpt=event.clause.text,
                                detail={
                                    "clause_id": event.clause.clause_id,
                                    "evidences": [e.to_dict() for e in decision.evidences],
                                },
                            )

        canonical_tokens = coalesce_tokens(all_tokens)
        token_sig = tuple(
            (
                t.kind.value,
                t.char_start,
                t.char_end,
                t.byte_start,
                t.byte_end,
                t.text,
                t.tag_name.value if t.tag_name else None,
                t.attributes,
                t.error_code.value if t.error_code else None,
            )
            for t in canonical_tokens
        )
        clause_sig = tuple(
            (
                c.clause_uid,
                c.clause_type,
                c.parent_clause_id,
                c.char_start,
                c.char_end,
                c.byte_start,
                c.byte_end,
                c.text,
                tuple((r.level, r.category, r.char_start, r.char_end, r.text) for r in c.risk_annotations),
            )
            for c in all_clauses
        )
        decision_sig = tuple(
            (
                d.action.value,
                d.clause.clause_uid,
                d.quarantine_code.value if d.quarantine_code else None,
                tuple(e.clash_kind.value for e in d.evidences),
            )
            for d in all_decisions
        )
        quarantine_sig = tuple(
            (
                q.error_code.value,
                q.char_start,
                q.char_end,
                q.byte_start,
                q.byte_end,
                q.resync_action.value,
            )
            for q in isolator.list_records(docket_id)
        )
        return CanonicalStreamOutcome(
            strategy=strategy,
            chunk_count=len(slices),
            total_bytes=stitcher.byte_offset,
            total_chars=stitcher.char_offset,
            token_signature=token_sig,
            clause_signature=clause_sig,
            decision_signature=decision_sig,
            quarantine_signature=quarantine_sig,
        )

    def verify_chunk_split_equivalence(
        self,
        payload: bytes,
        *,
        seed: int = 42,
        random_trials: int = 3,
        policy: RulebookPolicy | None = None,
    ) -> EquivalenceReport:
        rng = random.Random(seed)
        whole = self.execute_chunked_stream(
            payload,
            [max(1, len(payload))],
            strategy="whole",
            policy=policy,
        )
        one_byte = self.execute_chunked_stream(
            payload,
            [1] * max(1, len(payload)),
            strategy="1-byte",
            policy=policy,
        )
        outcomes = [whole, one_byte]
        for trial in range(random_trials):
            cuts = self._random_cuts(len(payload), rng)
            outcomes.append(
                self.execute_chunked_stream(
                    payload,
                    cuts,
                    strategy=f"random-{trial + 1}",
                    policy=policy,
                )
            )

        mismatches: list[str] = []
        for other in outcomes[1:]:
            if not whole.matches(other):
                mismatches.append(f"strategy {other.strategy} diverged from whole-buffer reference")

        return EquivalenceReport(
            payload_bytes=len(payload),
            strategies_tested=tuple(o.strategy for o in outcomes),
            all_equivalent=not mismatches,
            clause_count=len(whole.clause_signature),
            quarantine_count=len(whole.quarantine_signature),
            mismatches=tuple(mismatches),
        )

    def run_adversarial_fuzz(
        self,
        *,
        seed: int = 202611,
        cases: int = 24,
    ) -> FuzzSuiteReport:
        rng = random.Random(seed)
        corpus = self._build_adversarial_corpus(rng, cases)
        results: list[FuzzCaseResult] = []
        code_counts: dict[str, int] = {}
        unhandled = 0
        total_clauses = 0
        total_quarantined = 0

        for idx, (name, payload) in enumerate(corpus):
            try:
                report = self.verify_chunk_split_equivalence(
                    payload,
                    seed=seed + idx * 17,
                    random_trials=2,
                )
                whole = self.execute_chunked_stream(
                    payload,
                    [max(1, len(payload))],
                    strategy="inspect",
                )
                q_codes = tuple(item[0] for item in whole.quarantine_signature)
                for code in q_codes:
                    code_counts[str(code)] = code_counts.get(str(code), 0) + 1
                total_clauses += report.clause_count
                total_quarantined += report.quarantine_count
                results.append(
                    FuzzCaseResult(
                        case_name=name,
                        payload_bytes=len(payload),
                        equivalent=report.all_equivalent,
                        clause_count=report.clause_count,
                        quarantine_codes=tuple(str(c) for c in q_codes),
                    )
                )
            except Exception as exc:
                unhandled += 1
                results.append(
                    FuzzCaseResult(
                        case_name=name,
                        payload_bytes=len(payload),
                        equivalent=False,
                        clause_count=0,
                        quarantine_codes=(),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )

        return FuzzSuiteReport(
            seed=seed,
            cases_run=len(results),
            all_equivalent=all(r.equivalent for r in results) and unhandled == 0,
            unhandled_exceptions=unhandled,
            total_clauses_parsed=total_clauses,
            total_quarantined=total_quarantined,
            error_code_counts=code_counts,
            case_results=tuple(results),
        )

    def run_scale_benchmark(
        self,
        *,
        items: int = 1500,
        chunk_size: int = 97,
    ) -> BenchmarkReport:
        if items <= 0:
            raise ValueError("items must be positive")
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")

        payload = self._build_benchmark_payload(items)
        docket_id = "DKT-BENCH-001"
        policy = RulebookPolicy(rulebook_version="rb-bench-1", max_liability_cap_ratio=1.0)
        stitcher = SpanStitcher(strip_bom=True)
        lexer = MarkupLexer(LexerConfig(max_tag_chars=1024))
        fsm = ReviewStateMachine(docket_id, policy)
        arbiter = LiabilityClashArbiter(docket_id, policy)

        chunk_latencies_us: list[float] = []
        early_emitted = 0
        clean_committed = 0
        quarantined_clashes = 0
        clauses_processed = 0

        tracemalloc.start()
        t_start = time.perf_counter()
        chunks_processed = 0
        offset = 0
        total_len = len(payload)

        while offset < total_len:
            end = min(total_len, offset + chunk_size)
            part = payload[offset:end]
            is_last = end >= total_len
            offset = end

            c_start = time.perf_counter()
            decoded = stitcher.feed(part, eof=is_last)
            tokens = lexer.feed_chars(decoded.chars, eof=is_last)
            events = fsm.feed_tokens(tokens)
            if is_last:
                events.extend(
                    fsm.finalize(
                        eof_char_offset=stitcher.char_offset,
                        eof_byte_offset=stitcher.byte_offset,
                    )
                )
            for event in events:
                if event.kind == FsmEventKind.CLAUSE_COMPLETED and event.clause is not None:
                    clauses_processed += 1
                    decision = arbiter.arbitrate(event.clause)
                    if decision.action == ArbitrationAction.EARLY_EMIT:
                        early_emitted += 1
                    elif decision.action == ArbitrationAction.COMMIT_CLEAN:
                        clean_committed += 1
                    elif decision.action == ArbitrationAction.QUARANTINE_CLASH:
                        quarantined_clashes += 1
            c_elapsed_us = (time.perf_counter() - c_start) * 1_000_000.0
            chunk_latencies_us.append(c_elapsed_us)
            chunks_processed += 1

        elapsed_s = max(time.perf_counter() - t_start, 1e-9)
        current_mem, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        sorted_lat = sorted(chunk_latencies_us)
        p50 = sorted_lat[len(sorted_lat) // 2] if sorted_lat else 0.0
        p95_idx = min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))
        p95 = sorted_lat[p95_idx] if sorted_lat else 0.0

        return BenchmarkReport(
            items=items,
            chunk_size=chunk_size,
            total_bytes=total_len,
            total_chars=stitcher.char_offset,
            chunks_processed=chunks_processed,
            clauses_processed=clauses_processed,
            early_emitted=early_emitted,
            clean_committed=clean_committed,
            quarantined_clashes=quarantined_clashes,
            elapsed_ms=elapsed_s * 1000.0,
            chunks_per_sec=chunks_processed / elapsed_s,
            clauses_per_sec=clauses_processed / elapsed_s,
            p50_chunk_us=p50,
            p95_chunk_us=p95,
            current_memory_bytes=current_mem,
            peak_memory_bytes=peak_mem,
            bytes_per_clause_overhead=peak_mem / float(max(1, clauses_processed)),
        )

    @staticmethod
    def _slice_payload(payload: bytes, chunk_sizes: list[int]) -> list[bytes]:
        if not payload:
            return [b""]
        slices: list[bytes] = []
        pos = 0
        idx = 0
        while pos < len(payload):
            size = chunk_sizes[idx] if idx < len(chunk_sizes) else len(payload) - pos
            size = max(1, size)
            slices.append(payload[pos : pos + size])
            pos += size
            idx += 1
        return slices

    @staticmethod
    def _random_cuts(total_len: int, rng: random.Random) -> list[int]:
        if total_len <= 0:
            return [1]
        cuts: list[int] = []
        remaining = total_len
        while remaining > 0:
            step = rng.randint(1, min(9, remaining))
            cuts.append(step)
            remaining -= step
        return cuts

    def _build_adversarial_corpus(
        self,
        rng: random.Random,
        cases: int,
    ) -> list[tuple[str, bytes]]:
        fixed: list[tuple[str, bytes]] = [
            (
                "bom_cjk_escaped_quotes",
                b"\xef\xbb\xbf"
                + (
                    '[[CLAUSE id="A-1" type="definition" note="bracket ]] inside \\"quote\\""]]'
                    "第1条 合同标的《设备清单》含转义 \\[\\[TAG\\]\\] 与符号 §100。"
                    "[[/CLAUSE]]"
                ).encode("utf-8"),
            ),
            (
                "malformed_utf8_and_truncated_tail",
                b'[[CLAUSE id="U-1" type="notice"]]Notice \xff\xfe body '
                + "中文条款".encode("utf-8")[:2]
                + b"[[/CLAUSE]]\xe4\xb8",
            ),
            (
                "unclosed_tag_eof",
                '[[CLAUSE id="E-1" type="notice"]]Valid[[/CLAUSE]][[CLAUSE id="E-2" type="indemnity"'.encode("utf-8"),
            ),
            (
                "tag_overflow_resync",
                ('[[CLAUSE id="OVF" note="' + ("x" * 320) + '"]]tail[[CLAUSE id="OK" type="notice"]]ok[[/CLAUSE]]').encode("utf-8"),
            ),
            (
                "mismatched_nested_risk_close",
                '[[CLAUSE id="M-1" type="liability_cap"]]Cap 50% [[RISK level="high"]]unclosed risk[[/CLAUSE]][[/RISK]]'.encode("utf-8"),
            ),
            (
                "excess_nesting_depth",
                (
                    '[[CLAUSE id="D1" type="definition"]]'
                    '[[CLAUSE id="D2" type="definition"]]'
                    '[[CLAUSE id="D3" type="definition"]]'
                    '[[CLAUSE id="D4" type="definition"]]'
                    '[[CLAUSE id="D5" type="definition"]]deep[[/CLAUSE]]'
                    "[[/CLAUSE]][[/CLAUSE]][[/CLAUSE]][[/CLAUSE]]"
                ).encode("utf-8"),
            ),
            (
                "eof_truncated_clause",
                '[[CLAUSE id="T-1" type="indemnity"]]卖方承担赔偿责任，但数据流在此中断'.encode("utf-8"),
            ),
            (
                "liability_clash_bilingual",
                (
                    '[[CLAUSE id="L-1" type="liability_cap"]]累计赔偿上限不超过合同总额的80%，且不承担间接损失。[[/CLAUSE]]'
                    '[[CLAUSE id="L-2" type="indemnity"]]如违约则承担无限连带责任，包含一切间接损失。[[/CLAUSE]]'
                ).encode("utf-8"),
            ),
            (
                "cap_ratio_contradiction",
                (
                    '[[CLAUSE id="C-1" type="liability_cap"]]Liability capped at 60% of contract value.[[/CLAUSE]]'
                    '[[CLAUSE id="C-2" type="warranty"]]Warranty cap limited to 25% of contract value.[[/CLAUSE]]'
                ).encode("utf-8"),
            ),
            (
                "invalid_attributes_and_markdown_brackets",
                'See [Annex 1](a1) [[CLAUSE bad==attr]]body[[/CLAUSE]] [[UNKNOWN x="1"]]ok'.encode("utf-8"),
            ),
        ]

        corpus = list(fixed[: max(1, cases)])
        fragments = [
            '[[CLAUSE id="R-{i}" type="definition"]]第{i}条 定义：设备验收标准 \\[\\[REF\\]\\]。[[/CLAUSE]]',
            '[[CLAUSE id="R-{i}" type="liability_cap"]]Cap not exceed 75% of contract value.[[/CLAUSE]]',
            '[[CLAUSE id="R-{i}" type="indemnity"]]Unlimited liability including consequential damages.[[/CLAUSE]]',
            '[[CLAUSE id="R-{i}" type="notice"]][Section {i}][[RISK level="medium" note="a]]b"]]check[[/RISK]][[/CLAUSE]]',
            '[[CLAUSE id="R-{i}" type="broken" missing_eq]]orphan[[/RISK]]',
        ]
        while len(corpus) < cases:
            idx = len(corpus) + 1
            chosen = [rng.choice(fragments).format(i=idx * 10 + j) for j in range(rng.randint(2, 4))]
            raw = bytearray("\n".join(chosen).encode("utf-8"))
            if rng.random() < 0.35 and len(raw) > 10:
                pos = rng.randint(1, len(raw) - 2)
                raw[pos : pos + 1] = b"\xfe"
            if rng.random() < 0.25 and len(raw) > 20:
                del raw[-rng.randint(3, 12) :]
            corpus.append((f"rand_mutated_{idx:02d}", bytes(raw)))
        return corpus

    @staticmethod
    def _build_benchmark_payload(items: int) -> bytes:
        parts: list[str] = ["# Benchmark Master Agreement\n"]
        parts.append(
            '[[CLAUSE id="BASE-CAP" type="liability_cap"]]'
            "Base liability cap shall not exceed 100% of contract value and excludes consequential damages."
            "[[/CLAUSE]]\n"
        )
        for idx in range(1, items):
            mod = idx % 10
            if mod == 0:
                parts.append(
                    f'[[CLAUSE id="CL-{idx:05d}" type="indemnity"]]'
                    f"第{idx}条 违约条款：卖方承担无限连带责任并包含一切间接损失。"
                    "[[/CLAUSE]]\n"
                )
            elif mod == 5:
                parts.append(
                    f'[[CLAUSE id="CL-{idx:05d}" type="warranty"]]'
                    f"Section {idx}.1 Warranty liability capped at 100% of contract value."
                    "[[/CLAUSE]]\n"
                )
            else:
                parts.append(
                    f'[[CLAUSE id="CL-{idx:05d}" type="definition"]]'
                    f"第{idx}条 常规定义条款：引用附件 \\[\\[S-{idx}\\]\\] 与 [Ref {idx}](r{idx})。"
                    "[[/CLAUSE]]\n"
                )
        return "".join(parts).encode("utf-8")
