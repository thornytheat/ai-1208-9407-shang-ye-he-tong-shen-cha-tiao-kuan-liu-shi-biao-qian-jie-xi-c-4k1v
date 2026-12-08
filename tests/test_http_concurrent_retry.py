from __future__ import annotations

import base64
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen

from contract_clause_stream.runtime import ContractReviewPipeline, PipelineConfig
from contract_clause_stream.server import create_server


def _post(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get(url: str) -> dict:
    with urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestHttpConcurrentRetry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e2e_http_conc_")
        self.pipeline = ContractReviewPipeline(PipelineConfig(data_dir=Path(self._tmp.name)))
        self.httpd = create_server(self.pipeline, host="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3)
        self.pipeline.close()
        self._tmp.cleanup()

    def test_parallel_retry_of_same_shard_is_idempotent(self) -> None:
        _post(
            f"{self.base}/api/v1/dockets",
            {"docket_id": "DKT-HTTP-CONC", "contract_title": "t", "counterparty": "c"},
        )
        chunk = (
            '[[CLAUSE id="H-1" type="liability_cap"]]累计赔偿上限不超过合同总额的100%，不承担间接损失。[[/CLAUSE]]'
        ).encode("utf-8")
        body = {
            "chunk_b64": base64.b64encode(chunk).decode("ascii"),
            "eof": True,
            "idempotency_key": "shard-0001",
        }
        outcomes: list[dict] = []
        barrier = threading.Barrier(6)

        def worker() -> None:
            barrier.wait()
            outcomes.append(_post(f"{self.base}/api/v1/dockets/DKT-HTTP-CONC/feed", dict(body)))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        committed = sum(1 for o in outcomes if not o["duplicate_chunk"])
        duplicates = sum(1 for o in outcomes if o["duplicate_chunk"])
        self.assertEqual(committed, 1)
        self.assertEqual(duplicates, 5)
        summary = _get(f"{self.base}/api/v1/dockets/DKT-HTTP-CONC/clauses")
        self.assertEqual(summary["counts"]["clean_clauses"], 1)
        self.assertEqual(summary["counts"]["flagged_spans"], 0)


if __name__ == "__main__":
    unittest.main()
