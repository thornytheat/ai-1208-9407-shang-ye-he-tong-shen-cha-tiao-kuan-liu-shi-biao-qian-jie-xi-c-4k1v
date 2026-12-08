from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

from .docket_store.contracts import RulebookPolicy
from .fuzz_runner.service import ContractFuzzRunner
from .runtime import ContractReviewPipeline, PipelineConfig
from .server import create_server


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_fixture_path() -> Path:
    return _project_root() / "fixtures" / "sample_workload.json"


def _default_profile_path() -> Path:
    return _project_root() / "configs" / "profile.json"


def run_demo(*, fixture_path: Path | None = None, data_dir: Path | None = None) -> dict[str, object]:
    target_fixture = fixture_path or _default_fixture_path()
    workload = json.loads(target_fixture.read_text(encoding="utf-8"))
    temp_ctx = None
    if data_dir is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="contract_clause_demo_")
        active_dir = Path(temp_ctx.name)
    else:
        active_dir = data_dir

    try:
        profile_path = _default_profile_path()
        config = (
            PipelineConfig.from_profile(profile_path, data_dir=active_dir)
            if profile_path.is_file()
            else PipelineConfig(data_dir=active_dir)
        )
        pipeline = ContractReviewPipeline(config)
        try:
            contract_reports: list[dict[str, object]] = []
            for contract in workload["contracts"]:
                docket_id = str(contract["docket_id"])
                pipeline.create_docket(
                    docket_id=docket_id,
                    contract_title=str(contract["contract_title"]),
                    counterparty=str(contract["counterparty"]),
                )
                raw_bytes = str(contract["stream_text"]).encode("utf-8")
                # Stream in prime-sized 19-byte chunks to split UTF-8 CJK characters and tags.
                chunk_size = 19
                chunks_fed = 0
                for offset in range(0, len(raw_bytes), chunk_size):
                    part = raw_bytes[offset : offset + chunk_size]
                    is_last = offset + chunk_size >= len(raw_bytes)
                    pipeline.feed_chunk(docket_id, part, eof=is_last)
                    chunks_fed += 1
                summary = pipeline.get_docket_clauses(docket_id)
                contract_reports.append(
                    {
                        "docket_id": docket_id,
                        "chunks_fed": chunks_fed,
                        "counts": summary["counts"],
                        "clean_clause_ids": [c["clause_id"] for c in summary["clean_clauses"]],
                        "quarantined_clause_ids": [
                            c["clause_id"] for c in summary["quarantined_clauses"]
                        ],
                        "flagged_error_codes": [
                            f["error_code"] for f in summary["flagged_spans"]
                        ],
                    }
                )

            upgrade_cfg = workload.get("rulebook_upgrade", {})
            upgraded_version = str(upgrade_cfg.get("upgraded_version", "rb-2026.2"))
            upgraded_cap = float(upgrade_cfg.get("upgraded_max_cap_ratio", 0.5))
            upgrade_result = pipeline.register_rulebook(
                RulebookPolicy(
                    rulebook_version=upgraded_version,
                    max_liability_cap_ratio=upgraded_cap,
                ),
                activate=True,
                isolate_stale=True,
            )

            return {
                "workload": workload.get("workload_name", "demo"),
                "journal_mode": pipeline.store.journal_mode(),
                "contracts": contract_reports,
                "rulebook_upgrade": upgrade_result,
            }
        finally:
            pipeline.close()
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def run_bench(*, items: int = 1500, chunk_size: int = 97) -> dict[str, object]:
    runner = ContractFuzzRunner()
    report = runner.run_scale_benchmark(items=items, chunk_size=chunk_size)
    return report.to_dict()


def run_fuzz(*, seed: int = 202611, cases: int = 24) -> dict[str, object]:
    runner = ContractFuzzRunner()
    report = runner.run_adversarial_fuzz(seed=seed, cases=cases)
    return report.to_dict()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="contract-clause-stream",
        description="Streaming commercial contract clause parser and liability clash isolator.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end procurement and M&A clause stream demo")
    p_demo.add_argument("--fixture", type=Path, default=None, help="Optional workload JSON file")
    p_demo.add_argument("--data-dir", type=Path, default=None, help="Optional SQLite data directory")

    p_bench = sub.add_parser("bench", help="Run throughput, P95 latency, and memory benchmark")
    p_bench.add_argument("--items", type=int, default=1500, help="Number of clauses to stream")
    p_bench.add_argument("--chunks", type=int, default=97, help="Chunk byte size for streaming")

    p_fuzz = sub.add_parser("fuzz", help="Run chunk-split equivalence and adversarial markup fuzzer")
    p_fuzz.add_argument("--seed", type=int, default=202611, help="PRNG seed")
    p_fuzz.add_argument("--cases", type=int, default=24, help="Number of adversarial test cases")

    p_serve = sub.add_parser("serve", help="Run threaded HTTP API server")
    p_serve.add_argument("--host", default="0.0.0.0", help="Bind host address")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port")
    p_serve.add_argument("--data-dir", type=Path, default=None, help="Optional SQLite data directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        result = run_demo(fixture_path=args.fixture, data_dir=args.data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "bench":
        result = run_bench(items=args.items, chunk_size=args.chunks)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "fuzz":
        result = run_fuzz(seed=args.seed, cases=args.cases)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result.get("all_equivalent") or int(result.get("unhandled_exceptions", 0)) > 0:
            return 1
        return 0

    if args.command == "serve":
        profile_path = _default_profile_path()
        config = (
            PipelineConfig.from_profile(profile_path, data_dir=args.data_dir)
            if profile_path.is_file()
            else PipelineConfig(data_dir=args.data_dir) if args.data_dir else PipelineConfig()
        )
        pipeline = ContractReviewPipeline(config)
        httpd = create_server(pipeline, host=args.host, port=args.port)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
            pipeline.close()
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
