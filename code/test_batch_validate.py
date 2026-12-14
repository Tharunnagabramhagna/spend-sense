import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from batch_validate import run_batch, select_requests
from main import CSV_FIELDS


class BatchValidationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.request_file = "requests.csv"
        self.output = self.root / "sample.csv"
        self.traces = self.root / "trace"
        (self.root / self.request_file).write_text(
            "case_id,as_of,budget_usd\ncase_a,2026-02-01,100\ncase_b,2026-02-02,25\n", encoding="utf-8",
        )

    @staticmethod
    def plan(case_id, creative_approval=None):
        metrics = [{"ad_variant_id": "ad_x", "creative_approval": creative_approval}] if creative_approval else []
        return {
            "case_id": case_id, "unallocated_budget_usd": 100 if case_id == "case_a" else 25,
            "allocations_json": [], "decision_metrics_json": metrics,
            "creative_recommendations_json": [], "comparisons_json": [], "evidence_refs_json": [],
            "rationale": "Hold spending.",
        }

    def test_publishes_exact_schema_and_independent_case_verdicts(self):
        def fake_plan(data_dir, case_id, *, request_file, creative_approver):
            with creative_approver.trace_path.open("a", encoding="utf-8") as trace:
                json.dump({"case_id": case_id, "ad_id": "ad_x", "decision": "match", "model": "test-model",
                           "elapsed_seconds": 2.5, "usage": {"input_tokens": 7, "output_tokens": 3}}, trace)
                trace.write("\n")
            return self.plan(case_id)

        with patch("batch_validate.build_plan", side_effect=fake_plan):
            summary = run_batch(self.root, self.request_file, (), self.output, self.traces)
        with self.output.open(encoding="utf-8", newline="") as source:
            reader = csv.DictReader(source)
            self.assertEqual(reader.fieldnames, list(CSV_FIELDS))
            self.assertEqual([row["case_id"] for row in reader], ["case_a", "case_b"])
        self.assertEqual(summary["passed"], 2)
        self.assertEqual(summary["models"]["test-model"], {"calls": 2, "unverified": 0, "calls_with_usage": 2,
                                                          "elapsed_seconds": 5.0, "prompt_tokens": 14,
                                                          "completion_tokens": 6, "total_tokens": 20})
        verdicts = [json.loads(line) for line in (self.traces / "verdicts.jsonl").read_text().splitlines()]
        self.assertEqual([verdict["verdict"] for verdict in verdicts], ["passed", "passed"])
        self.assertEqual([verdict["models"]["test-model"]["calls"] for verdict in verdicts], [1, 1])

    def test_unverified_model_does_not_hide_successful_csv_generation(self):
        def fake_plan(data_dir, case_id, *, request_file, creative_approver):
            creative_approver.trace_path.write_text(
                json.dumps({"case_id": case_id, "ad_id": "ad_x", "decision": "unknown", "model": "test-model",
                            "reason": "The model request timed out.", "elapsed_seconds": 4.0}) + "\n",
                encoding="utf-8",
            )
            return self.plan(case_id, {"decision": "unknown", "reason": "The model request timed out."})

        with patch("batch_validate.build_plan", side_effect=fake_plan):
            summary = run_batch(self.root, self.request_file, ("case_a",), self.output, self.traces)
        self.assertTrue(self.output.is_file())
        self.assertEqual(summary["needs_review"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["models"]["test-model"]["calls_with_usage"], 0)
        self.assertEqual(summary["models"]["test-model"]["unverified"], 1)
        verdict = json.loads((self.traces / "verdicts.jsonl").read_text())
        self.assertEqual(verdict["verdict"], "needs_review")
        self.assertTrue(any("timed out" in finding for finding in verdict["findings"]))
        self.assertIn("**needs_review**", (self.traces / "evaluation.md").read_text(encoding="utf-8"))
        self.assertIn("calls_with_usage: 0", (self.traces / "usage_report.md").read_text(encoding="utf-8"))
        self.assertTrue(summary["csv_sha256"])

    def test_an_incomplete_batch_preserves_existing_csv_and_logs_every_case(self):
        self.output.write_text("previous verified output", encoding="utf-8")
        with patch("batch_validate.build_plan", side_effect=[RuntimeError("planner failed"), self.plan("case_b")]):
            summary = run_batch(self.root, self.request_file, (), self.output, self.traces)
        self.assertIsNone(summary["csv"])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(self.output.read_text(), "previous verified output")
        verdicts = [json.loads(line) for line in (self.traces / "verdicts.jsonl").read_text().splitlines()]
        self.assertEqual([verdict["verdict"] for verdict in verdicts], ["failed", "passed"])

    def test_rejects_duplicate_and_unknown_request_selectors(self):
        path = self.root / self.request_file
        with self.assertRaisesRegex(ValueError, "Select each request once|Select each case once"):
            select_requests(path, ("case_a", "case_a"))
        with self.assertRaisesRegex(ValueError, "Unknown case IDs"):
            select_requests(path, ("case_missing",))
