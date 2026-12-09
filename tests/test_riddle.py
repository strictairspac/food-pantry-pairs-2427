import http.client
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Thread
from unittest import TestCase

from app.access import Actor
from app.domain import riddle
from app.domain.riddle import (
    BATCHES_PER_LOT,
    FAMILIES,
    HOUSEHOLD,
    SUPPLIERS,
    IssueLedger,
    build_lots,
    build_receipt,
    legacy_source_manifest,
    missing_sources,
    quarantine,
    recommend,
    source_manifest,
)
from app.http_api import create_server
from tests.support import VIEWER

# 谜面要求：四个窗口并发查单，每次等候不超过 25 毫秒。
LATENCY_BUDGET_MS = 25.0
VIEW_TOKEN = "riddle-viewer-is-local-only-0001"
EDIT_TOKEN = "riddle-editor-is-local-only-0002"
PUBLISH_TOKEN = "riddle-publisher-is-local-only-0003"


class SourceManifestTests(TestCase):
    def setUp(self):
        self.rows = build_lots()

    def test_each_good_registered_as_32_batches_with_distinct_lot_ids(self):
        # 甲的谷、豆各拆成 32 批登记；货没变，批号唯一可追溯。
        self.assertEqual(len(self.rows), len(SUPPLIERS) * len(FAMILIES) * BATCHES_PER_LOT)
        self.assertEqual(len({row["id"] for row in self.rows}), len(self.rows))
        for supplier in SUPPLIERS:
            for family in FAMILIES:
                ids = [row["id"] for row in self.rows
                       if row["supplier"] == supplier and row["family"] == family]
                self.assertEqual(len(ids), BATCHES_PER_LOT)

    def test_manifest_lists_all_four_source_pairings(self):
        columns = source_manifest(self.rows)
        sources = {(c["grain_supplier"], c["pulse_supplier"]) for c in columns}
        # 四种来源搭配全部列齐：甲谷甲豆、甲谷乙豆、乙谷甲豆、乙谷乙豆。
        self.assertEqual(sources, set((g, p) for g in SUPPLIERS for p in SUPPLIERS))
        self.assertEqual(len(columns), len(SUPPLIERS) * len(SUPPLIERS))
        for column in columns:
            self.assertEqual(len(column["lot_pairs"]), BATCHES_PER_LOT ** 2)

    def test_legacy_manifest_omits_yi_grain_jia_pulse(self):
        legacy = legacy_source_manifest(self.rows)
        legacy_sources = {(c["grain_supplier"], c["pulse_supplier"]) for c in legacy}
        # 四栏配套清单漏了「乙谷配甲豆」。
        self.assertNotIn(("yi", "jia"), legacy_sources)
        self.assertEqual(missing_sources(self.rows), [("yi", "jia")])
        # 完整清单正好补齐缺失的那一栏，其余三栏与历史清单一致。
        full = {(c["grain_supplier"], c["pulse_supplier"]) for c in source_manifest(self.rows)}
        self.assertEqual(full - legacy_sources, {("yi", "jia")})


class HouseholdRecommendationTests(TestCase):
    def setUp(self):
        self.rows = build_lots()

    def test_near_expiry_jia_grain_excluded_yi_grain_means_one_less_bag(self):
        rec = recommend(self.rows)
        # 甲谷两小袋够吃但下次开站前到期（剩余 1 天 < min_days=2），不发。
        self.assertNotEqual(rec.grain_supplier, "jia")
        # 乙谷一大袋够吃且少拎一袋：谷只拎 1 袋。
        self.assertEqual(rec.grain_supplier, "yi")
        grain_line = next(line for line in rec.lines if line["family"] == "grain")
        self.assertEqual(grain_line["bags"], 1)
        self.assertEqual(grain_line["servings"], HOUSEHOLD["people"])
        # 临期的甲谷批号不会出现在任何凭条行里。
        self.assertFalse(any(line["lot_id"].startswith("jia-grain") for line in rec.lines))

    def test_jia_grain_becomes_eligible_when_picked_up_earlier(self):
        # 领取日提前到 19，甲谷剩余 2 天达到下限；此时甲谷需 2 袋，乙谷只需 1 袋，
        # 推荐仍按「少拎一袋」选乙谷，证明排序由袋数而非供应商决定。
        rec = recommend(self.rows, day=19)
        self.assertEqual(rec.grain_supplier, "yi")
        self.assertEqual(rec.total_bags, 2)

    def test_receipt_records_actual_lot_ids_and_bag_counts(self):
        rec = recommend(self.rows)
        receipt = build_receipt("H-0004", rec)
        self.assertEqual(receipt["intake"], "H-0004")
        self.assertEqual(receipt["pair_id"], rec.pair_id)
        # 凭条写准实发批号和袋数：两行各对应一个真实在库批号。
        ids = {line["lot_id"] for line in receipt["lines"]}
        self.assertEqual(ids, {rec.grain_lot, rec.pulse_lot})
        self.assertTrue(all(line["bags"] >= 1 for line in receipt["lines"]))
        self.assertEqual(sum(line["bags"] for line in receipt["lines"]), receipt["total_bags"])
        on_file = {row["id"]: row for row in self.rows}
        for line in receipt["lines"]:
            self.assertIn(line["lot_id"], on_file)
            self.assertEqual(line["bags"], -(-HOUSEHOLD["people"] // on_file[line["lot_id"]]["per_bag"]))


class QuarantineAndIdempotencyTests(TestCase):
    def setUp(self):
        self.rows = build_lots()

    def test_quarantined_lot_is_avoided_by_new_manifest_and_recommendation(self):
        target = "yi-grain-01"
        sealed = quarantine(self.rows, target)
        # 封存一批后，新单的四栏清单不再包含该批号。
        for column in source_manifest(sealed):
            self.assertFalse(any(pair["grain_lot"] == target for pair in column["lot_pairs"]))
        rec = recommend(sealed)
        self.assertNotEqual(rec.grain_lot, target)
        self.assertEqual(rec.grain_lot, "yi-grain-02")
        # 重复封存同一批应被拒绝。
        with self.assertRaisesRegex(ValueError, "already removed"):
            quarantine(sealed, target)

    def test_retry_same_household_deducts_grain_only_once(self):
        ledger = IssueLedger(self.rows)
        rec = recommend(self.rows)
        first = ledger.issue("H-0004", rec)
        stock_after_first = {line["lot_id"]: ledger.stock_of(line["lot_id"])
                             for line in first["receipt"]["lines"]}
        # 同一户重试：返回同一张凭条，不再扣粮。
        retry = ledger.issue("H-0004", rec)
        self.assertTrue(retry["already_issued"])
        self.assertFalse(retry["deducted"])
        self.assertEqual(retry["receipt"], first["receipt"])
        for lot_id, stock in stock_after_first.items():
            self.assertEqual(ledger.stock_of(lot_id), stock)
        # 不同户各扣各的。
        other = ledger.issue("H-0005", rec)
        self.assertFalse(other["already_issued"])
        self.assertTrue(other["deducted"])
        self.assertEqual(len(ledger.receipts()), 2)

    def test_concurrent_identical_retries_share_one_receipt_and_one_deduction(self):
        ledger = IssueLedger(self.rows)
        rec = recommend(self.rows)
        workers = 8
        gate = Barrier(workers)

        def retry(_):
            gate.wait(timeout=5)
            return ledger.issue("H-0004", rec)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(retry, range(workers)))
        deducted = [out for out in outcomes if out["deducted"]]
        self.assertEqual(len(deducted), 1)
        self.assertEqual(len({json.dumps(o["receipt"], sort_keys=True) for o in outcomes}), 1)
        expected = {line["lot_id"]: 100 - line["bags"]
                    for line in deducted[0]["receipt"]["lines"]}
        for lot_id, stock in expected.items():
            self.assertEqual(ledger.stock_of(lot_id), stock)


class RiddleCliTests(TestCase):
    def run_cli(self, *args, input_json=None):
        import subprocess
        import sys
        return subprocess.run([sys.executable, "-m", "app", *args],
                              input=json.dumps(input_json) if input_json is not None else None,
                              capture_output=True, text=True, timeout=10)

    def test_cli_riddle_emits_manifest_recommendation_and_receipt(self):
        result = self.run_cli("riddle", "examples/riddle-request.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(len(payload["source_columns"]), 4)
        self.assertEqual(payload["legacy_missing_sources"], [["yi", "jia"]])
        self.assertEqual(payload["recommendation"]["grain_lot"], "yi-grain-01")
        self.assertEqual({line["lot_id"] for line in payload["receipt"]["lines"]},
                         {"yi-grain-01", "yi-pulse-01"})

    def test_cli_riddle_stdin_quarantine_avoids_sealed_lot(self):
        request = {"intake": "H-0004", "people": 4, "day": 20, "quarantine": ["yi-grain-01"]}
        result = self.run_cli("riddle", "-", input_json=request)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["recommendation"]["grain_lot"], "yi-grain-02")
        # 封存后两栏乙谷来源各少 32 个批号配对（1024 → 992）。
        yi_columns = [c for c in payload["source_columns"] if c["grain_supplier"] == "yi"]
        self.assertTrue(yi_columns)
        self.assertTrue(all(c["lot_pair_count"] == 992 for c in yi_columns))
        receipt_lots = {line["lot_id"] for line in payload["receipt"]["lines"]}
        self.assertNotIn("yi-grain-01", receipt_lots)


class ConcurrentWindowLatencyTests(TestCase):
    def setUp(self):
        from app.service import CatalogService
        self.temporary = tempfile.TemporaryDirectory(prefix="riddle-concurrency-")
        self.addCleanup(self.temporary.cleanup)
        self.catalog = CatalogService(Path(self.temporary.name) / "catalog.sqlite3")
        self.generation = self.catalog.seed()["generation"]
        tokens = {VIEW_TOKEN: VIEWER,
                  EDIT_TOKEN: Actor("riddle-editor", "editor"),
                  PUBLISH_TOKEN: Actor("riddle-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def test_four_concurrent_windows_each_wait_under_25ms(self):
        query = {"people": 4, "day": 20, "diet": "plant", "avoid": ["peanut"]}
        body = json.dumps({"query": query})

        def one_search(_):
            connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
            try:
                started = time.perf_counter()
                connection.request("POST", "/v1/search", body,
                                   {"Authorization": f"Bearer {VIEW_TOKEN}",
                                    "Content-Type": "application/json"})
                response = connection.getresponse()
                elapsed_ms = (time.perf_counter() - started) * 1000
                payload = json.loads(response.read())
                return response.status, elapsed_ms, payload["generation"]
            finally:
                connection.close()

        # 四轮并发，每轮四个窗口同时发单。
        latencies = []
        for round_no in range(4):
            gate = Barrier(4)

            def gated(index):
                gate.wait(timeout=5)
                return one_search(index)

            with ThreadPoolExecutor(max_workers=4) as pool:
                round_results = list(pool.map(gated, range(4)))
            self.assertTrue(all(status == 200 for status, _, _ in round_results))
            self.assertTrue(all(generation == self.generation for _, _, generation in round_results))
            latencies.extend(elapsed for _, elapsed, _ in round_results)
        self.assertLess(max(latencies), LATENCY_BUDGET_MS)
