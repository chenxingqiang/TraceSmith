"""Tests for step attribution of GPU activity and interval arithmetic."""

import copy
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quality import analyze  # noqa: E402
from step_summary import annotate_steps  # noqa: E402

ORIGIN = 1000000000000000000


def span(start, end):
    return {"start_ns": str(ORIGIN + start), "end_ns": str(ORIGIN + end)}


def fixture():
    step = {"vllm.phase": "decode", "vllm.step": "3", "vllm.scheduled_tokens": "2"}
    return [
        {"type": "metadata", "pid": 12, "clock": "mcpti_timestamp_ns", "start_ns": str(ORIGIN)},
        dict(type="operation", id="1", parent="0", name="decode step", **span(100, 200), **step),
        dict(
            type="api",
            name="mcGraphLaunch",
            operation="1",
            context=7,
            correlation=42,
            **span(120, 125),
        ),
        dict(
            type="gpu",
            role="kernel",
            name="gemm",
            device=0,
            context=7,
            stream=0,
            correlation=42,
            **span(300, 400),
        ),
        dict(
            type="gpu",
            role="kernel",
            name="activation",
            device=0,
            context=7,
            stream=0,
            correlation=42,
            **span(350, 450),
        ),
        dict(
            type="gpu",
            role="memcpy",
            name="copy",
            device=1,
            context=7,
            stream=2,
            correlation=42,
            **span(500, 520),
        ),
        {
            "type": "quality",
            "errors": 0,
            "dropped": 0,
            "omitted": 0,
            "open_operations": 0,
            "open_apis": 0,
            "shutdown": "runtime_all_visible_devices_synchronized",
        },
    ]


def without_api(rows):
    rows = [row for row in rows if row["type"] != "api"]
    rows[0]["api_mode"] = "none"
    return rows


class StepSummaryTests(unittest.TestCase):
    def report(self, rows):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "capture.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            return analyze(path)

    def summary(self, rows):
        report = self.report(rows)
        self.assertIn("step_summary", report, report)
        return report["step_summary"]

    def test_gpu_work_after_cpu_span_is_attributed_and_busy_is_union(self):
        summary = self.summary(fixture())
        step = summary["steps"][0]
        self.assertEqual(step["cpu_span_ns"], 100)
        self.assertEqual((step["gpu_start_ns"], step["gpu_end_ns"]), (300, 520))
        self.assertEqual(step["gpu_span_ns"], 220)
        self.assertEqual(step["gpu_busy_ns"], 170)
        self.assertEqual(step["gpu_sum_ns"], 220)
        self.assertEqual(step["gpu_gap_ns"], 50)
        self.assertEqual(step["gpu_events"], 3)
        self.assertEqual(step["gpu_by_role"], {"kernel": 2, "memcpy": 1})
        self.assertEqual(summary["origin_ns_exact"], str(ORIGIN))
        self.assertEqual(step["devices"][0]["gpu_busy_ns"], 150)
        self.assertEqual(step["devices"][1]["gpu_busy_ns"], 20)

    def test_gpu_only_has_unknown_step_metrics(self):
        summary = self.summary(without_api(fixture()))
        step = summary["steps"][0]
        self.assertEqual(step["association_status"], "not_collected")
        self.assertIsNone(step["gpu_events"])
        self.assertIsNone(step["gpu_busy_ns"])
        self.assertEqual(summary["unattributed_gpu_by_reason"], {"not_collected": 3})

    def test_idle_step_has_zero_activity(self):
        rows = [row for row in fixture() if row["type"] != "gpu"]
        step = self.summary(rows)["steps"][0]
        self.assertEqual(step["gpu_busy_ns"], 0)
        self.assertEqual(step["gpu_events"], 0)
        self.assertIsNone(step["gpu_span_ns"])
        self.assertEqual(step["association_status"], "no_correlated_activity")

    def test_context_scopes_correlation_and_nested_marker_resolves(self):
        rows = fixture()
        nested = dict(type="operation", id="2", parent="1", name="inner", **span(110, 190))
        rows.insert(2, nested)
        rows[3]["operation"] = "2"
        other = copy.deepcopy(rows[3])
        other.update(context=8, operation="0")
        rows.append(other)
        self.assertEqual(self.summary(rows)["steps"][0]["gpu_events"], 3)

    def test_ambiguous_api_does_not_assign_step(self):
        rows = fixture()
        rows.append(copy.deepcopy(rows[2]))
        summary = self.summary(rows)
        self.assertEqual(summary["steps"][0]["gpu_events"], 0)
        self.assertEqual(summary["unattributed_gpu_by_reason"], {"ambiguous_api": 3})

    def test_orphan_operation_is_not_matched_by_time(self):
        rows = fixture()
        rows[2]["operation"] = "99"
        summary = self.summary(rows)
        self.assertEqual(summary["steps"][0]["gpu_events"], 0)
        self.assertEqual(summary["unattributed_gpu_by_reason"], {"unknown_operation": 3})

    def test_duplicate_marker_id_rejects_summary(self):
        rows = fixture()
        rows.append(copy.deepcopy(rows[1]))
        report = self.report(rows)
        self.assertFalse(report["accepted"])
        self.assertIn("Duplicate operation id", report.get("error", ""))

    def test_parent_cycle_rejects_summary(self):
        rows = fixture()
        rows[1]["parent"] = "1"
        rows[1].pop("vllm.phase")
        rows[1].pop("vllm.step")
        report = self.report(rows)
        self.assertFalse(report["accepted"])
        self.assertIn("operation parent cycle", report.get("error", ""))

    def test_zero_duration_gpu_event_remains_counted(self):
        rows = fixture()
        rows[3]["end_ns"] = rows[3]["start_ns"]
        step = self.summary(rows)["steps"][0]
        self.assertEqual(step["gpu_events"], 3)
        self.assertEqual(step["gpu_busy_ns"], 120)

    def test_invalid_step_parent_rejected_in_any_api_mode(self):
        for parent in ("1", "not-an-integer"):
            for mode in ("full", "none"):
                with self.subTest(parent=parent, mode=mode):
                    rows = fixture()
                    rows[1]["parent"] = parent
                    if mode == "none":
                        rows = without_api(rows)
                    report = self.report(rows)
                    self.assertFalse(report["accepted"])
                    self.assertIn("error", report)

    def test_annotation_preserves_original_numeric_tokens(self):
        original = (
            '{"traceEvents":['
            '{"cat":"gpu.kernel","ph":"X","ts":10000000000000.001,"dur":0.719,"args":{}},'
            '{"ph":"s","ts":10000000000000.001,"id":9007199254740993},'
            '{"cat":"cpu.operation","ph":"X","ts":0.100,"dur":0.100,"args":{"id":"1"}}'
            ']}'
        )
        summary = self.summary(fixture())
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "trace.json"
            path.write_text(original)
            annotate_steps(path, summary)
            after = json.loads(path.read_text(), parse_float=Decimal)
            for event in after["traceEvents"]:
                if "args" in event:
                    event["args"] = {
                        key: value
                        for key, value in event["args"].items()
                        if not key.startswith("step_summary.")
                    }
            self.assertEqual(after, json.loads(original, parse_float=Decimal))
