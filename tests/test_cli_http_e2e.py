from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from contract_clause_stream.cli import main as cli_main
from contract_clause_stream.runtime import ContractReviewPipeline, PipelineConfig
from contract_clause_stream.server import create_server


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestCliAndHttpE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e2e_contract_stream_")
        self.data_dir = Path(self._tmp.name)
        self.pipeline = ContractReviewPipeline(PipelineConfig(data_dir=self.data_dir))
        self.httpd = create_server(self.pipeline, host="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3)
        self.pipeline.close()
        self._tmp.cleanup()

    def test_healthz_and_routes_endpoints(self) -> None:
        status_h, health = _http_json(f"{self.base_url}/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["journal_mode"], "wal")

        status_r, routes = _http_json(f"{self.base_url}/routes")
        self.assertEqual(status_r, 200)
        paths = {item["path"] for item in routes["routes"]}
        self.assertIn("/api/v1/dockets", paths)
        self.assertIn("/api/v1/rulebooks", paths)

    def test_http_docket_stream_clash_detection_and_base64_split(self) -> None:
        st, created = _http_json(
            f"{self.base_url}/api/v1/dockets",
            method="POST",
            payload={
                "docket_id": "DKT-HTTP-1",
                "contract_title": "设备采购协议",
                "counterparty": "星河科技",
            },
        )
        self.assertEqual(st, 201)
        self.assertEqual(created["docket"]["revision"], 1)

        doc = (
            '[[CLAUSE id="C-1" type="definition"]]第1条 定义条款。[[/CLAUSE]]'
            '[[CLAUSE id="C-2" type="liability_cap"]]累计赔偿上限不超过合同总额的100%，不承担间接损失。[[/CLAUSE]]'
            '[[CLAUSE id="C-3" type="indemnity"]]卖方承担无限连带责任并包含一切间接损失。[[/CLAUSE]]'
        ).encode("utf-8")

        # Split inside multi-byte CJK sequences using base64 chunk transport.
        step = 17
        for offset in range(0, len(doc), step):
            part = doc[offset : offset + step]
            is_last = offset + step >= len(doc)
            fst, _ = _http_json(
                f"{self.base_url}/api/v1/dockets/DKT-HTTP-1/feed",
                method="POST",
                payload={
                    "chunk_b64": base64.b64encode(part).decode("ascii"),
                    "eof": is_last,
                },
            )
            self.assertEqual(fst, 200)

        gst, summary = _http_json(f"{self.base_url}/api/v1/dockets/DKT-HTTP-1/clauses")
        self.assertEqual(gst, 200)
        self.assertEqual(summary["counts"]["clean_clauses"], 2)
        self.assertEqual(summary["counts"]["quarantined_clauses"], 1)
        self.assertEqual(summary["quarantined_clauses"][0]["clause_id"], "C-3")
        self.assertEqual(summary["flagged_spans"][0]["error_code"], "LIABILITY_CLASH")

    def test_http_rulebook_upgrade_propagates_stale_isolation(self) -> None:
        _http_json(
            f"{self.base_url}/api/v1/dockets",
            method="POST",
            payload={
                "docket_id": "DKT-UPG-1",
                "contract_title": "M&A SPA",
                "counterparty": "North Star Ltd.",
            },
        )
        _http_json(
            f"{self.base_url}/api/v1/dockets/DKT-UPG-1/feed",
            method="POST",
            payload={
                "chunk": '[[CLAUSE id="M-1" type="liability_cap"]]Cap not exceed 80% of contract value.[[/CLAUSE]]',
                "eof": False,
            },
        )
        rst, upgraded = _http_json(
            f"{self.base_url}/api/v1/rulebooks",
            method="POST",
            payload={
                "rulebook_version": "rb-2026.9",
                "max_liability_cap_ratio": 0.5,
                "activate": True,
                "isolate_stale": True,
            },
        )
        self.assertEqual(rst, 201)
        self.assertEqual(upgraded["stale_clauses_isolated"], 1)

        # Feeding a new clause to the stale-bound docket must quarantine it as STALE_RULEBOOK.
        fst, feed_res = _http_json(
            f"{self.base_url}/api/v1/dockets/DKT-UPG-1/feed",
            method="POST",
            payload={
                "chunk": '[[CLAUSE id="M-2" type="notice"]]Notice text.[[/CLAUSE]]',
                "eof": True,
            },
        )
        self.assertEqual(fst, 200)
        self.assertEqual(feed_res["new_flagged_spans"][0]["error_code"], "STALE_RULEBOOK")

    def test_http_docket_recall_and_subsequent_feed_rejected(self) -> None:
        _http_json(
            f"{self.base_url}/api/v1/dockets",
            method="POST",
            payload={
                "docket_id": "DKT-REC-1",
                "contract_title": "Procurement",
                "counterparty": "Alpha",
            },
        )
        _http_json(
            f"{self.base_url}/api/v1/dockets/DKT-REC-1/feed",
            method="POST",
            payload={"chunk": '[[CLAUSE id="R-1" type="notice"]]Notice[[/CLAUSE]]', "eof": False},
        )
        st, recalled = _http_json(
            f"{self.base_url}/api/v1/dockets/DKT-REC-1/recall",
            method="POST",
            payload={"reason": "deal_terminated"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(recalled["isolated_clause_count"], 1)

        st_after, _ = _http_json(
            f"{self.base_url}/api/v1/dockets/DKT-REC-1/feed",
            method="POST",
            payload={"chunk": "late", "eof": True},
        )
        self.assertEqual(st_after, 409)

    def test_cli_demo_subcommand_outputs_valid_json(self) -> None:
        buf = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(buf):
            rc = cli_main(["demo"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["journal_mode"], "wal")
        self.assertEqual(len(data["contracts"]), 2)
        self.assertGreater(data["rulebook_upgrade"]["stale_clauses_isolated"], 0)

    def test_cli_bench_and_fuzz_subcommands_exit_zero(self) -> None:
        import contextlib

        buf_bench = io.StringIO()
        with contextlib.redirect_stdout(buf_bench):
            rc_b = cli_main(["bench", "--items", "250", "--chunks", "64"])
        self.assertEqual(rc_b, 0)
        bench_data = json.loads(buf_bench.getvalue())
        self.assertEqual(bench_data["clauses_processed"], 250)

        buf_fuzz = io.StringIO()
        with contextlib.redirect_stdout(buf_fuzz):
            rc_f = cli_main(["fuzz", "--cases", "12", "--seed", "9407"])
        self.assertEqual(rc_f, 0)
        fuzz_data = json.loads(buf_fuzz.getvalue())
        self.assertTrue(fuzz_data["all_equivalent"])
        self.assertEqual(fuzz_data["unhandled_exceptions"], 0)


if __name__ == "__main__":
    unittest.main()
