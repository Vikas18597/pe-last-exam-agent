"""Offline unit tests for tools/acp telemetry reconciliation, default-OFF driver, and manifest guards."""

from __future__ import annotations

from contextlib import nullcontext, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import subprocess
import tempfile
import textwrap
import unittest
from unittest import mock
import zipfile

from tools.acp import (
    acp_single_session_driver as driver,
    workspace_manifest as wm,
)
from tools.acp.acp_single_session_driver import build_episode_telemetry
from tools.acp.telemetry import reconcile_session_usage


def _framed_events(*events: dict, turn_id: str = "first-frame") -> list[dict]:
    return [
        {"type": "assistant.turn_start", "data": {"turnId": turn_id}},
        *[{"type": event["type"], "data": {**event["data"], "turnId": turn_id}} for event in events],
        {"type": "assistant.turn_end", "data": {"turnId": turn_id}},
    ]


def _usage(**fields) -> dict:
    """Usage payload that explicitly reports every component counter (zero unless given)."""
    return {
        "inputTokens": 0, "cachedReadTokens": 0, "cachedWriteTokens": 0,
        "outputTokens": 0, "thoughtTokens": 0, **fields,
    }


def _make_minimal_xlsx(path: Path, sheet_specs: list[tuple[str, list[list[str]]]]) -> None:
    """Create a valid minimal .xlsx workbook using pure Python stdlib zipfile + XML."""
    wb_sheets = []
    wb_rels = []
    ct_overrides = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    ]
    sheet_xmls: dict[str, str] = {}
    for idx, (sname, rows) in enumerate(sheet_specs, start=1):
        wb_sheets.append(f'<sheet name="{sname}" sheetId="{idx}" r:id="rId{idx}"/>')
        wb_rels.append(
            f'<Relationship Id="rId{idx}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        ct_overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
        row_xmls = []
        for r_idx, row in enumerate(rows, start=1):
            cells = []
            for c_idx, val in enumerate(row):
                col_letter = chr(ord("A") + c_idx)
                esc = str(val).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                cells.append(
                    f'<c r="{col_letter}{r_idx}" t="inlineStr"><is><t>{esc}</t></is></c>'
                )
            row_xmls.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        sheet_xmls[f"xl/worksheets/sheet{idx}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
        )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(ct_overrides)
        + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(wb_sheets)}</sheets></workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels)
        + "</Relationships>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        for member, xml_body in sheet_xmls.items():
            zf.writestr(member, xml_body)


# Real Stage-1A copilot --acp 1.0.127 cumulative usage vectors (report.md Section 6.1)
SDS_TURN1_USAGE = {
    "inputTokens": 4_840_675,
    "cachedReadTokens": 4_315_147,
    "cachedWriteTokens": 0,
    "outputTokens": 145_308,
    "thoughtTokens": 68_278,
    "totalTokens": 4_985_983,
}
SDS_TURN2_CUMULATIVE_USAGE = {
    "inputTokens": 5_941_071,
    "cachedReadTokens": 5_397_647,
    "cachedWriteTokens": 0,
    "outputTokens": 152_448,
    "thoughtTokens": 70_387,
    "totalTokens": 6_093_519,
}

D26_TURN1_USAGE = {
    "inputTokens": 48_726_154,
    "cachedReadTokens": 48_047_016,
    "cachedWriteTokens": 0,
    "outputTokens": 250_485,
    "thoughtTokens": 75_963,
    "totalTokens": 48_976_639,
}
D26_TURN2_CUMULATIVE_USAGE = {
    "inputTokens": 54_147_163,
    "cachedReadTokens": 53_429_167,
    "cachedWriteTokens": 0,
    "outputTokens": 264_666,
    "thoughtTokens": 79_627,
    "totalTokens": 54_411_829,
}


class TestAcpTelemetryReconciliation(unittest.TestCase):
    """Council-mandatory replay reconciliation tests for cumulative and per-turn ACP usage."""

    def _assert_zero_double_count_invariant(self, rec: dict) -> None:
        self.assertTrue(rec["reconciliation_verified"])
        turns = rec["turns"]
        self.assertEqual(
            sum(t["delta_input_tokens"] for t in turns),
            rec["session_total_input_tokens"],
        )
        self.assertEqual(
            sum(t["delta_cached_read_tokens"] for t in turns),
            rec["session_total_cached_read_tokens"],
        )
        self.assertEqual(
            sum(t["delta_cached_write_tokens"] for t in turns),
            rec["session_total_cached_write_tokens"],
        )
        self.assertEqual(
            sum(t["delta_uncached_input_tokens"] for t in turns),
            rec["session_total_uncached_input_tokens"],
        )
        self.assertEqual(
            sum(t["delta_output_tokens"] for t in turns),
            rec["session_total_output_tokens"],
        )
        self.assertEqual(
            sum(t["delta_thought_tokens"] for t in turns),
            rec["session_total_thought_tokens"],
        )
        self.assertAlmostEqual(
            sum(t["delta_stage2_usd"] for t in turns),
            rec["session_total_stage2_usd"],
            places=12,
        )

    def test_single_turn_cumulative_replay(self) -> None:
        rec = reconcile_session_usage([SDS_TURN1_USAGE], accounting_mode="auto")
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["usage_accounting_mode"], "cumulative")
        self.assertFalse(rec["non_monotonic_fallback"])
        self.assertEqual(rec["turn_1_delta_input_tokens"], 4_840_675)
        self.assertEqual(rec["turn_1_delta_cached_read_tokens"], 4_315_147)
        self.assertEqual(rec["turn_1_delta_output_tokens"], 145_308)
        self.assertEqual(rec["turn_1_delta_thought_tokens"], 68_278)
        self.assertAlmostEqual(rec["turn_1_delta_cache_read_ratio"], 0.8914, places=4)
        self.assertAlmostEqual(rec["turn_1_delta_stage2_usd"], 2.201738, places=6)
        self.assertAlmostEqual(rec["session_total_stage2_usd"], 2.201738, places=6)
        self.assertEqual(rec["added_token_cost_pct"], 0.0)

    def test_stage1a_sds_two_turn_cumulative_replay(self) -> None:
        for mode in ("auto", "cumulative"):
            with self.subTest(accounting_mode=mode):
                rec = reconcile_session_usage(
                    [SDS_TURN1_USAGE, SDS_TURN2_CUMULATIVE_USAGE],
                    accounting_mode=mode,
                )
                self._assert_zero_double_count_invariant(rec)
                self.assertEqual(rec["usage_accounting_mode"], "cumulative")
                self.assertFalse(rec["non_monotonic_fallback"])

                # Exact incremental Turn-2 deltas (Section 6.1 SDS row)
                self.assertEqual(rec["turn_2_delta_input_tokens"], 1_100_396)
                self.assertEqual(rec["turn_2_delta_cached_read_tokens"], 1_082_500)
                self.assertEqual(rec["turn_2_delta_output_tokens"], 7_140)
                self.assertEqual(rec["turn_2_delta_thought_tokens"], 2_109)
                self.assertEqual(rec["turn_2_delta_cache_read_ratio"], 0.9837)
                self.assertAlmostEqual(rec["turn_1_delta_stage2_usd"], 2.2017, places=4)
                self.assertAlmostEqual(rec["turn_2_delta_stage2_usd"], 0.1616, places=4)
                self.assertEqual(rec["added_token_cost_pct"], 7.34)

                # Session total must equal Turn-2 cumulative total, NOT Turn1 + Turn2 raw
                self.assertEqual(rec["session_total_input_tokens"], 5_941_071)
                self.assertEqual(rec["session_total_cached_read_tokens"], 5_397_647)
                self.assertEqual(rec["session_total_output_tokens"], 152_448)
                self.assertEqual(rec["session_total_thought_tokens"], 70_387)
                self.assertAlmostEqual(rec["session_total_stage2_usd"], 2.36332, places=5)
                # Raw usage preserved alongside deltas
                self.assertEqual(rec["turns"][1]["raw_usage"]["input_tokens"], 5_941_071)

    def test_stage1a_d26_two_turn_cumulative_replay(self) -> None:
        rec = reconcile_session_usage(
            [D26_TURN1_USAGE, D26_TURN2_CUMULATIVE_USAGE],
            accounting_mode="auto",
        )
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["usage_accounting_mode"], "cumulative")
        self.assertEqual(rec["turn_2_delta_input_tokens"], 5_421_009)
        self.assertEqual(rec["turn_2_delta_cached_read_tokens"], 5_382_151)
        self.assertEqual(rec["turn_2_delta_output_tokens"], 14_181)
        self.assertEqual(rec["turn_2_delta_thought_tokens"], 3_664)
        self.assertEqual(rec["turn_2_delta_cache_read_ratio"], 0.9928)
        self.assertAlmostEqual(rec["turn_1_delta_stage2_usd"], 6.5009, places=4)
        self.assertAlmostEqual(rec["turn_2_delta_stage2_usd"], 0.5683, places=4)
        self.assertEqual(rec["added_token_cost_pct"], 8.74)
        self.assertEqual(rec["session_total_input_tokens"], 54_147_163)
        self.assertEqual(rec["session_total_output_tokens"], 264_666)
        self.assertAlmostEqual(rec["session_total_stage2_usd"], 7.069177, places=6)

    def test_three_turn_cumulative_replay_exact_reconciliation(self) -> None:
        t1 = {
            "inputTokens": 1_000_000,
            "cachedReadTokens": 800_000,
            "cachedWriteTokens": 50_000,
            "outputTokens": 20_000,
            "thoughtTokens": 5_000,
            "totalTokens": 1_020_000,
        }
        t2 = {
            "inputTokens": 1_500_000,
            "cachedReadTokens": 1_280_000,
            "cachedWriteTokens": 60_000,
            "outputTokens": 25_000,
            "thoughtTokens": 7_000,
            "totalTokens": 1_525_000,
        }
        t3 = {
            "inputTokens": 2_250_000,
            "cachedReadTokens": 2_010_000,
            "cachedWriteTokens": 65_000,
            "outputTokens": 31_000,
            "thoughtTokens": 9_500,
            "totalTokens": 2_281_000,
        }
        rec = reconcile_session_usage([t1, t2, t3], accounting_mode="cumulative")
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["usage_accounting_mode"], "cumulative")
        self.assertEqual(rec["turn_1_delta_input_tokens"], 1_000_000)
        self.assertEqual(rec["turn_2_delta_input_tokens"], 500_000)
        self.assertEqual(rec["turn_3_delta_input_tokens"], 750_000)
        self.assertEqual(rec["turn_3_delta_cached_read_tokens"], 730_000)
        self.assertEqual(rec["turn_3_delta_cached_write_tokens"], 5_000)
        self.assertEqual(rec["turn_3_delta_output_tokens"], 6_000)
        self.assertEqual(rec["turn_3_delta_thought_tokens"], 2_500)
        self.assertEqual(rec["session_total_input_tokens"], 2_250_000)
        self.assertEqual(rec["session_total_cached_read_tokens"], 2_010_000)
        self.assertEqual(rec["session_total_cached_write_tokens"], 65_000)
        self.assertEqual(rec["session_total_output_tokens"], 31_000)
        self.assertEqual(rec["session_total_thought_tokens"], 9_500)

    def test_per_turn_mode_non_cumulative_payloads(self) -> None:
        t1 = _usage(inputTokens=2_000_000, cachedReadTokens=1_500_000, outputTokens=40_000,
                    thoughtTokens=10_000, totalTokens=2_040_000)
        t2 = _usage(inputTokens=600_000, cachedReadTokens=580_000, outputTokens=6_000,
                    thoughtTokens=1_500, totalTokens=606_000)
        rec = reconcile_session_usage([t1, t2], accounting_mode="per_turn")
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["usage_accounting_mode"], "per_turn")
        self.assertFalse(rec["non_monotonic_fallback"])
        self.assertEqual(rec["turn_1_delta_input_tokens"], 2_000_000)
        self.assertEqual(rec["turn_2_delta_input_tokens"], 600_000)
        self.assertEqual(rec["session_total_input_tokens"], 2_600_000)
        self.assertEqual(rec["session_total_cached_read_tokens"], 2_080_000)
        self.assertEqual(rec["session_total_output_tokens"], 46_000)
        self.assertEqual(rec["session_total_thought_tokens"], 11_500)
        self.assertGreater(rec["added_token_cost_pct"], 0.0)

    def test_edge_case_zero_turn1_tokens(self) -> None:
        t1 = _usage(totalTokens=0)
        t2 = _usage(inputTokens=100_000, cachedReadTokens=90_000, outputTokens=1_000,
                    thoughtTokens=200, totalTokens=101_000)
        rec = reconcile_session_usage([t1, t2], accounting_mode="auto")
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["turn_1_delta_stage2_usd"], 0.0)
        self.assertIsNone(rec["turn_1_delta_cache_read_ratio"])
        self.assertEqual(rec["turn_2_delta_input_tokens"], 100_000)
        self.assertGreater(rec["turn_2_delta_stage2_usd"], 0.0)
        self.assertIsNone(rec["added_token_cost_pct"])

    def test_edge_case_turn2_skipped(self) -> None:
        rec = reconcile_session_usage(
            [SDS_TURN1_USAGE, None],
            accounting_mode="auto",
            executed_flags=[True, False],
        )
        self._assert_zero_double_count_invariant(rec)
        self.assertFalse(rec["turns"][1]["executed"])
        self.assertEqual(rec["turn_2_delta_input_tokens"], 0)
        self.assertEqual(rec["turn_2_delta_stage2_usd"], 0.0)
        self.assertIsNone(rec["turn_2_delta_cache_read_ratio"])
        self.assertEqual(rec["added_token_cost_pct"], 0.0)
        self.assertEqual(rec["session_total_input_tokens"], SDS_TURN1_USAGE["inputTokens"])

    def test_edge_case_zero_delta_turn2(self) -> None:
        rec = reconcile_session_usage(
            [SDS_TURN1_USAGE, dict(SDS_TURN1_USAGE)],
            accounting_mode="auto",
        )
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["usage_accounting_mode"], "cumulative")
        self.assertEqual(rec["turn_2_delta_input_tokens"], 0)
        self.assertEqual(rec["turn_2_delta_cached_read_tokens"], 0)
        self.assertEqual(rec["turn_2_delta_output_tokens"], 0)
        self.assertEqual(rec["turn_2_delta_thought_tokens"], 0)
        self.assertIsNone(rec["turn_2_delta_cache_read_ratio"])
        self.assertEqual(rec["turn_2_delta_stage2_usd"], 0.0)
        self.assertEqual(rec["added_token_cost_pct"], 0.0)

    def test_edge_case_unexpected_non_monotonic_fallback(self) -> None:
        t1 = _usage(inputTokens=4_000_000, cachedReadTokens=3_500_000, outputTokens=100_000,
                    thoughtTokens=20_000, totalTokens=4_100_000)
        t2_drop = _usage(inputTokens=900_000, cachedReadTokens=850_000, outputTokens=8_000,
                         thoughtTokens=1_200, totalTokens=908_000)
        for mode in ("auto", "cumulative"):
            with self.subTest(requested_mode=mode):
                rec = reconcile_session_usage([t1, t2_drop], accounting_mode=mode)
                self._assert_zero_double_count_invariant(rec)
                self.assertEqual(rec["usage_accounting_mode"], "per_turn_fallback")
                self.assertTrue(rec["non_monotonic_fallback"])
                self.assertEqual(rec["turn_1_delta_input_tokens"], 4_000_000)
                self.assertEqual(rec["turn_2_delta_input_tokens"], 900_000)
                self.assertEqual(rec["session_total_input_tokens"], 4_900_000)
                self.assertEqual(rec["session_total_output_tokens"], 108_000)
                self.assertTrue(rec["accounting_notes"])

    def test_invalid_accounting_mode_raises(self) -> None:
        with self.assertRaises(ValueError):
            reconcile_session_usage([SDS_TURN1_USAGE], accounting_mode="bogus")

    def test_stage2_receipt_reports_fixed_hydrogen_reference_rates(self) -> None:
        rec = reconcile_session_usage([SDS_TURN1_USAGE])
        self.assertEqual(rec["pricing"], {
            "uncached_input_per_m": 1.50, "cached_read_per_m": 0.075, "output_per_m": 7.50,
        })

    def test_stage2_receipt_prices_isolated_opus_tokens_and_alias(self) -> None:
        cases = (
            ("uncached_input_tokens", _usage(inputTokens=1, totalTokens=1), 0.000004),
            ("cached_read_tokens", _usage(inputTokens=1, cachedReadTokens=1, totalTokens=1), 0.00000020),
            ("cached_read_tokens", {
                "input_tokens": 0, "cached_read_tokens": 1, "cached_write_tokens": 0,
                "output_tokens": 0, "thought_tokens": 0, "total_tokens": 1,
            }, 0.00000020),
            ("output_tokens", _usage(outputTokens=1, totalTokens=1), 0.000020),
        )
        for token_field, usage, expected_usd in cases:
            with self.subTest(usage=usage):
                rec = reconcile_session_usage([usage], model="claude-opus-5.5", accounting_mode="per_turn")
                alias = reconcile_session_usage(
                    [usage], model="google-cloud/claude-opus-5-5", accounting_mode="per_turn",
                )
                self.assertEqual(rec, alias)
                self.assertTrue(rec["reconciliation_verified"])
                self.assertEqual(rec["pricing_model"], "claude-opus-5.5")
                self.assertEqual(rec["pricing"], {
                    "uncached_input_per_m": 4.00, "cached_read_per_m": 0.20, "output_per_m": 20.00,
                })
                for field in ("uncached_input_tokens", "cached_read_tokens", "output_tokens"):
                    self.assertEqual(rec[f"session_total_{field}"], int(field == token_field))
                self.assertAlmostEqual(rec["turns"][0]["delta_stage2_usd"], expected_usd, places=18)
                self.assertAlmostEqual(rec["turn_1_delta_stage2_usd"], expected_usd, places=18)
                self.assertAlmostEqual(rec["session_total_stage2_usd"], expected_usd, places=18)
                rec["pricing"]["output_per_m"] = -1.0
                again = reconcile_session_usage([usage], model="claude-opus-5.5", accounting_mode="per_turn")
                self.assertEqual(again["pricing"], {
                    "uncached_input_per_m": 4.00, "cached_read_per_m": 0.20, "output_per_m": 20.00,
                })
                self.assertAlmostEqual(again["session_total_stage2_usd"], expected_usd, places=18)

    def test_build_episode_telemetry_auto_detects_events_vs_acp_response(self) -> None:
        # Case 1: ACP response cumulative payloads (usage_event_count == 0)
        t1_sum = driver._summarize_events_slice([], {"result": {"usage": SDS_TURN1_USAGE}})
        t2_sum = driver._summarize_events_slice([], {"result": {"usage": SDS_TURN2_CUMULATIVE_USAGE}})
        tel_acp = build_episode_telemetry(t1_sum, t2_sum, turn2_executed=True, accounting_mode="auto")
        self._assert_zero_double_count_invariant(tel_acp)
        self.assertEqual(tel_acp["usage_accounting_mode"], "cumulative")
        self.assertEqual(tel_acp["added_token_cost_pct"], 7.34)

        # Case 2: Sliced events.jsonl assistant.usage events (already per-turn)
        t1_ev = {"type": "assistant.usage", "data": _usage(
            model="gemini-4-hydrogen", inputTokens=100_000, cachedReadTokens=80_000,
            outputTokens=2_000, totalTokens=102_000,
        )}
        t2_ev = {"type": "assistant.usage", "data": _usage(
            model="gemini-4-hydrogen", inputTokens=120_000, cachedReadTokens=115_000,
            outputTokens=3_000, totalTokens=123_000,
        )}
        t1_ev_sum = driver._summarize_events_slice(
            _framed_events(t1_ev), {"result": {"usage": {"totalTokens": 102_000}}}
        )
        t2_ev_sum = driver._summarize_events_slice(
            _framed_events(t2_ev, turn_id="second-frame"),
            {"result": {"usage": {"totalTokens": 225_000}}}, followup=True,
        )
        tel_ev = build_episode_telemetry(t1_ev_sum, t2_ev_sum, turn2_executed=True, accounting_mode="auto")
        self._assert_zero_double_count_invariant(tel_ev)
        self.assertEqual(tel_ev["usage_accounting_mode"], "per_turn")
        self.assertEqual(tel_ev["requested_usage_accounting_mode"], "auto")
        self.assertEqual(tel_ev["usage_source"], "events_slice")
        self.assertEqual(tel_ev["session_total_input_tokens"], 220_000)
        self.assertEqual(tel_ev["session_total_output_tokens"], 5_000)

    def test_partial_event_coverage_uses_both_checkpoints_or_marks_usage_incomplete(self) -> None:
        event = {"type": "assistant.usage", "data": _usage(inputTokens=120)}
        checkpoint1 = {"result": {"usage": _usage(inputTokens=100)}}
        checkpoint2 = {"result": {"usage": _usage(inputTokens=220)}}
        second_frame = _framed_events(event, turn_id="second-frame")
        for first, second in (
            ([], second_frame),
            (_framed_events(event), []),
            (_framed_events(event), [event, *second_frame]),
            (_framed_events(event), [second_frame[0], event, *second_frame[1:]]),
        ):
            with self.subTest(first=first, second=second):
                turn1 = driver._summarize_events_slice(first, checkpoint1)
                turn2 = driver._summarize_events_slice(second, checkpoint2, followup=True)
                rec = build_episode_telemetry(turn1, turn2, turn2_executed=True)
                self.assertEqual(rec["usage_source"], "acp_response_usage")
                self.assertEqual(rec["session_total_input_tokens"], 220)
                self.assertEqual(rec["turn_2_delta_input_tokens"], 120)
                missing = build_episode_telemetry(
                    turn1, driver._summarize_events_slice(second, None, followup=True), turn2_executed=True
                )
                self.assertFalse(missing["reconciliation_verified"])
                self.assertIsNone(missing["turn_2_delta_input_tokens"])
                self.assertIsNone(missing["added_token_cost_pct"])

    def test_closed_event_frames_must_agree_with_comparable_checkpoints(self) -> None:
        def summary(count, checkpoint, *, followup):
            events = _framed_events(
                {"type": "assistant.usage", "data": _usage(inputTokens=count, totalTokens=count)},
                turn_id="second" if followup else "first",
            )
            return driver._summarize_events_slice(events, {"result": {"usage": checkpoint}}, followup=followup)

        first = summary(100, _usage(inputTokens=100, totalTokens=100), followup=False)
        for mode, second_checkpoint in (("auto", 300), ("per_turn", 200)):
            with self.subTest(mode=mode):
                second = summary(120, _usage(inputTokens=second_checkpoint, totalTokens=second_checkpoint), followup=True)
                rec = build_episode_telemetry(first, second, turn2_executed=True, accounting_mode=mode)
                self.assertEqual(rec["usage_source"], "acp_response_usage")
                self.assertEqual(rec["turn_2_delta_total_tokens"], 200)
                self.assertEqual(rec["session_total_tokens"], 300)
        partial = summary(120, {"totalTokens": 300}, followup=True)
        rec = build_episode_telemetry(first, partial, turn2_executed=True)
        self.assertFalse(rec["reconciliation_verified"])
        self.assertEqual(rec["session_total_tokens"], 300)
        matching = summary(200, {"totalTokens": 300}, followup=True)
        rec = build_episode_telemetry(first, matching, turn2_executed=True)
        self.assertEqual(rec["usage_source"], "events_slice")
        self.assertEqual(rec["session_total_tokens"], 300)
        components = summary(200, {"inputTokens": 300, "cachedReadTokens": 0, "outputTokens": 0}, followup=True)
        rec = build_episode_telemetry(first, components, turn2_executed=True)
        self.assertEqual(rec["usage_source"], "events_slice")
        self.assertEqual(rec["session_total_tokens"], 300)
        for checkpoint in (None, {"cachedReadTokens": 0, "outputTokens": 0}):
            with self.subTest(unconfirmed_checkpoint=checkpoint):
                second = summary(120, checkpoint, followup=True)
                rec = build_episode_telemetry(first, second, turn2_executed=True)
                self.assertEqual(rec["usage_source"], "incomplete")
                self.assertFalse(rec["reconciliation_verified"])
                self.assertIsNone(rec["session_total_tokens"])
                self.assertIsNone(rec["added_token_cost_pct"])
        events = _framed_events({"type": "assistant.usage", "data": _usage(inputTokens=100, outputTokens=10)})
        observed_total = {"result": {"usage": _usage(inputTokens=100, outputTokens=10, totalTokens=130)}}
        saturated = driver._summarize_events_slice(events, observed_total)
        rec = build_episode_telemetry(saturated, None, turn2_executed=False)
        self.assertEqual(rec["usage_source"], "acp_response_usage")
        self.assertEqual(rec["session_total_tokens"], 130)

    def test_absent_usage_is_not_an_observed_zero(self) -> None:
        for missing in (None, {}, {"unrecognized": 0}):
            with self.subTest(missing=missing):
                rec = reconcile_session_usage([missing], accounting_mode="per_turn")
                self.assertIsNone(rec["session_total_tokens"])
                self.assertFalse(rec["reconciliation_verified"])
        zero = reconcile_session_usage([{"totalTokens": 0}])
        self.assertEqual(zero["session_total_tokens"], 0)
        self.assertIsNone(zero["session_total_input_tokens"])
        self.assertFalse(zero["reconciliation_verified"])

    def test_counters_absent_from_a_checkpoint_are_unknown_not_zero(self) -> None:
        # Cumulative checkpoints: the second reports only the running total (250).
        rec = reconcile_session_usage([
            {"inputTokens": 100, "outputTokens": 10, "totalTokens": 110},
            {"totalTokens": 250},
        ])
        self.assertEqual(rec["usage_accounting_mode"], "cumulative")
        self.assertFalse(rec["non_monotonic_fallback"])
        self.assertEqual(rec["turn_2_delta_total_tokens"], 140)
        self.assertEqual(rec["session_total_tokens"], 250)
        self.assertIsNone(rec["turn_2_delta_input_tokens"])
        self.assertIsNone(rec["session_total_output_tokens"])
        self.assertIsNone(rec["added_token_cost_pct"])
        self.assertFalse(rec["reconciliation_verified"])
        partial_event = {"type": "assistant.usage", "data": {"totalTokens": 5}}
        partial = driver._summarize_events_slice(_framed_events(partial_event), None)
        self.assertFalse(build_episode_telemetry(partial, None, turn2_executed=False)["reconciliation_verified"])

    def test_event_aggregation_preserves_per_call_cache_and_explicit_totals(self) -> None:
        events = _framed_events(
            {"type": "assistant.usage", "data": _usage(inputTokens=100, cachedReadTokens=20, outputTokens=10, totalTokens=135)},
            {"type": "assistant.usage", "data": _usage(inputTokens=10, cachedReadTokens=90, totalTokens=100)},
        )
        turn = driver._summarize_events_slice(events, {"result": {"usage": {"totalTokens": 235}}})
        rec = build_episode_telemetry(turn, None, turn2_executed=False)
        self.assertEqual(rec["turn_1_delta_total_tokens"], 235)
        self.assertEqual(rec["session_total_total_prompt_input_tokens"], 220)
        self.assertEqual(rec["session_total_uncached_input_tokens"], 110)
        self.assertAlmostEqual(rec["session_total_stage2_usd"], 0.00024825)

    def test_cache_convention_requires_distinguishing_evidence(self) -> None:
        first = _usage(inputTokens=100, cachedReadTokens=20, outputTokens=10, totalTokens=130)
        second = _usage(inputTokens=200, cachedReadTokens=40, outputTokens=20, totalTokens=260)
        rec = reconcile_session_usage([first, second])
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["turn_2_delta_uncached_input_tokens"], 100)
        self.assertEqual(rec["turn_2_delta_total_prompt_input_tokens"], 120)
        self.assertEqual(rec["turn_2_delta_cache_read_ratio"], 0.1667)
        self.assertAlmostEqual(rec["turn_2_delta_stage2_usd"], 0.0002265)

        per_turn = _usage(inputTokens=120, cachedReadTokens=20, outputTokens=10, totalTokens=130)
        event = {"type": "assistant.usage", "data": per_turn}
        turn1 = driver._summarize_events_slice(_framed_events(event), {"result": {"usage": first}})
        turn2 = driver._summarize_events_slice(
            _framed_events(event, turn_id="second"), {"result": {"usage": second}}, followup=True,
        )
        rec = build_episode_telemetry(turn1, turn2, turn2_executed=True)
        self.assertEqual(rec["usage_source"], "events_slice")
        self.assertEqual(rec["turn_2_delta_uncached_input_tokens"], 100)
        self.assertAlmostEqual(rec["turn_2_delta_stage2_usd"], 0.0002265)

        ambiguous = _usage(inputTokens=100, cachedReadTokens=20, outputTokens=10)
        for payloads in ([ambiguous], [first, {**second, "totalTokens": 220}]):
            with self.subTest(payloads=payloads):
                rec = reconcile_session_usage(payloads)
                self.assertFalse(rec["reconciliation_verified"])
                self.assertEqual(rec["session_total_input_tokens"], payloads[-1]["inputTokens"])
                self.assertIsNone(rec["session_total_uncached_input_tokens"])
                self.assertIsNone(rec["session_total_total_prompt_input_tokens"])
                self.assertIsNone(rec["session_total_cache_read_ratio"])
                self.assertIsNone(rec["session_total_stage2_usd"])

    def test_derived_counters_cannot_turn_cumulative_usage_into_per_turn_usage(self) -> None:
        rec = reconcile_session_usage([
            _usage(inputTokens=100, outputTokens=10, totalTokens=130),
            _usage(inputTokens=110, outputTokens=11),
        ])
        self.assertEqual(rec["usage_accounting_mode"], "cumulative")
        self.assertEqual(rec["session_total_input_tokens"], 110)
        self.assertEqual(rec["turn_2_delta_input_tokens"], 10)
        self.assertIsNone(rec["turns"][1]["raw_usage"]["total_tokens"])
        self.assertIsNone(rec["session_total_tokens"])
        rec = reconcile_session_usage([
            _usage(inputTokens=100, cachedReadTokens=110),
            _usage(inputTokens=120, cachedReadTokens=115),
        ])
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["turn_2_delta_total_prompt_input_tokens"], 25)
        self.assertEqual(rec["turn_2_delta_uncached_input_tokens"], 20)
        self.assertEqual(rec["session_total_total_prompt_input_tokens"], 235)
        self.assertEqual(rec["session_total_input_tokens"], 120)

    def test_explicit_total_only_drop_selects_per_turn_fallback(self) -> None:
        rec = reconcile_session_usage([
            {"inputTokens": 100, "outputTokens": 10, "totalTokens": 115},
            {"inputTokens": 101, "outputTokens": 10, "totalTokens": 114},
        ])
        self.assertEqual(rec["usage_accounting_mode"], "per_turn_fallback")
        self.assertEqual(rec["turn_2_delta_total_tokens"], 114)
        self.assertEqual(rec["session_total_tokens"], 229)

    def test_served_models_need_attributed_frames_and_fail_closed_on_conflict(self) -> None:
        model = "gemini-4-hydrogen"
        start = {"type": "assistant.turn_start", "data": {"turnId": "t"}}
        end = {"type": "assistant.turn_end", "data": {"turnId": "t"}}
        named_end = {"type": "assistant.turn_end", "data": {"turnId": "t", "model": model}}
        stray_usage = {"type": "assistant.usage", "data": _usage(model="other-model", inputTokens=1)}
        late_usage = {"type": "assistant.usage", "data": _usage(model=model, inputTokens=1)}
        attributed = _framed_events(late_usage)
        record = {"type": "session.usage_record", "data": {"modelMetrics": {model: {}}}}
        conflict = {"type": "session.usage_record", "data": {"modelMetrics": {model: {}, "other-model": {}}}}
        for followup, events, expected in (
            (True, [start, stray_usage, named_end], ["gemini-4-hydrogen", "other-model"]),
            (True, [start, named_end, start, end], []),
            (False, [start, named_end, start, end], []),
            (False, [record], [model]),
            (False, [conflict], [model, "other-model"]),
            (True, [record], []),
            (False, [start, end, record], [model]),
            (False, [*attributed, conflict], [model, "other-model"]),
            (True, [start, end, record], []),
            (True, [*attributed, conflict], [model, "other-model"]),
            (True, [{"type": "assistant.turn_start"}, late_usage, {"type": "assistant.turn_end"}], []),
            (True, [start, {"type": "assistant.turn_end", "data": {"model": model}}], []),
        ):
            with self.subTest(followup=followup, events=events):
                summary = driver._summarize_events_slice(events, None, followup=followup)
                self.assertEqual(summary["served_models"], expected)


class TestDefaultOffBaselineParity(unittest.TestCase):
    """Proves Turn-2 verification is strictly default-OFF and preserves byte-identical workspace."""

    def test_missing_readiness_helper_stops_before_requesting_token(self) -> None:
        with (
            mock.patch.object(driver, "find_copilot_exe", return_value=sys.executable),
            mock.patch.object(
                driver, "_resolve_helper_file",
                side_effect=[Path("fake-taskbox.py"), FileNotFoundError("readiness_check_v15a.py")],
            ),
            mock.patch.object(driver, "get_personal_token") as token,
        ):
            with self.assertRaisesRegex(FileNotFoundError, "readiness_check_v15a"):
                driver.run_acp_episode(task_container="offline", workdir=".", turn1_prompt="synthetic")
            token.assert_not_called()

    def test_failed_readiness_command_cannot_report_passed(self) -> None:
        failed = subprocess.CompletedProcess([], 1, '{"passed": true}\n', "")
        with mock.patch.object(driver, "_docker_exec_in_task", return_value=failed):
            self.assertFalse(driver.run_container_readiness(
                "tb", "tc", ".", 0, host_backup=dict.fromkeys(driver._BACKUP_NAMES, ""),
            )["passed"])

    def test_missing_backup_stops_before_starting_acp(self) -> None:
        with (
            mock.patch.object(driver, "find_copilot_exe", return_value=sys.executable),
            mock.patch.object(driver, "get_personal_token", return_value="offline"),
            mock.patch.object(driver, "_resolve_helper_file", return_value=Path("offline")),
            mock.patch.object(driver, "inject_container_helpers", return_value={"ok": True}),
            mock.patch.object(driver, "ACPClient") as client,
        ):
            with self.assertRaisesRegex(ValueError, "helper backup is incomplete"):
                driver.run_acp_episode(task_container="offline", workdir=".", turn1_prompt="synthetic")
            client.assert_not_called()

    def test_closed_stdio_fails_new_and_in_flight_rpc_without_timeout(self) -> None:
        script = textwrap.dedent("""\
            import json
            import sys

            request = json.loads(sys.stdin.readline())
            print(json.dumps({"id": request["id"], "result": {"sessionId": "offline"}}), flush=True)
            if sys.argv[1] == "in-flight":
                sys.stdin.readline()
        """)
        with tempfile.TemporaryDirectory() as td:
            for scenario in ("before-prompt", "in-flight"):
                with self.subTest(scenario=scenario):
                    client = driver.ACPClient(
                        [sys.executable, "-c", script, scenario], cwd=td, env=dict(os.environ)
                    )
                    try:
                        response = client.request("session/new", {}, timeout_s=5)
                        self.assertEqual(response["result"]["sessionId"], "offline")
                        if scenario == "in-flight":
                            response, status, latency = client.send_prompt("offline", "synthetic", timeout_s=5)
                            self.assertEqual(status, "error")
                            self.assertIn("EOF", response["error"]["message"])
                            self.assertIsNone(latency)
                        client.proc.wait(timeout=5)
                        client._stdout_thread.join(timeout=5)
                        with self.assertRaises(ConnectionError):
                            client.send_prompt("offline", "synthetic", timeout_s=0.1)
                        with self.assertRaises(ConnectionError):
                            client.request("session/new", {}, timeout_s=0.1)
                        with self.assertRaises(ConnectionError):
                            client.cancel_and_await_prompt("offline", queue.Queue(), grace_s=0.5)
                    finally:
                        client.close()

    def _assert_turn2_wire_prompt(self, blocks: list[dict], budget: int) -> None:
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "text")
        intro, manifest, checklist, edit_policy = blocks[0]["text"].split("\n### ")
        self.assertIn(f"**{budget} seconds**", intro)
        self.assertEqual(manifest.splitlines()[0], "Workspace Manifest (Read-Only Snapshot)")
        self.assertIn("Participant-supplied inputs (1):", manifest)
        self.assertIn("- `inputs/params.csv` (12 bytes;", manifest)
        self.assertIn("Current deliverables (1):", manifest)
        self.assertIn("- `output/deliverable.csv` (33 bytes;", manifest)
        self.assertEqual(checklist.splitlines()[0], "Mandatory 3-Point Verification Checklist")
        self.assertEqual(
            [line.split(" (", 1)[0] for line in checklist.splitlines() if line[:1].isdigit()],
            ["1. **Prompt & Exclusion Audit", "2. **Source Coverage Audit",
             "3. **Independent Numerical Recomputation"],
        )
        self.assertIn("exact prompt clause and exact artifact location", checklist)
        self.assertIn("every sheet of every `.xlsx`", checklist)
        self.assertIn("independently recompute key calculations in Python", checklist)
        self.assertTrue(edit_policy.startswith("Strict Edit Policy (Additive & Verified-Defect Only)"))

    def _write_fake_acp_server(
        self, path: Path, prompt_log_path: Path, *, corrupt: Path | None = None,
        models: tuple[str, str] = ("gemini-4-hydrogen", "gemini-4-hydrogen"),
        turn2_stop: str = "end_turn", turn2_edit: bytes = b"id,value\nBAD\n",
    ) -> None:
        """Write a minimal JSON-RPC 2.0 ACP server script that records prompts & returns cumulative usage.

        Turn 1 reports its model only through a session-wide ``session.usage_record``;
        Turn 2 names its model on its own ``assistant.turn_end`` frame.
        """
        script = textwrap.dedent(f"""\
            import json
            import os
            import pathlib
            import sys

            PROMPT_LOG = pathlib.Path({str(prompt_log_path)!r})
            SESSION_ID = "fake-acp-session-001"
            EVENTS = pathlib.Path(os.environ["COPILOT_HOME"]) / "session-state" / SESSION_ID / "events.jsonl"
            TARGET = {str(corrupt) if corrupt is not None else None!r}
            MODELS = {models!r}
            STOPS = ("end_turn", {turn2_stop!r})
            EDIT = {turn2_edit!r}
            CUMULATIVE_USAGES = [
                {json.dumps(SDS_TURN1_USAGE)},
                {json.dumps(SDS_TURN2_CUMULATIVE_USAGE)},
            ]
            prompt_count = 0

            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    resp = {{
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {{"agentInfo": {{"name": "FakeCopilot", "version": "1.0.127"}}}},
                    }}
                    sys.stdout.write(json.dumps(resp) + "\\n")
                    sys.stdout.flush()
                elif method == "session/new":
                    resp = {{
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {{"sessionId": SESSION_ID}},
                    }}
                    with PROMPT_LOG.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({{"created_session": resp["result"]["sessionId"]}}) + "\\n")
                    sys.stdout.write(json.dumps(resp) + "\\n")
                    sys.stdout.flush()
                elif method == "session/prompt":
                    prompt_count += 1
                    with PROMPT_LOG.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({{"turn": prompt_count, "params": msg.get("params")}}) + "\\n")
                    EVENTS.parent.mkdir(parents=True, exist_ok=True)
                    with EVENTS.open("a", encoding="utf-8") as fh:
                        if prompt_count == 1:
                            fh.write(json.dumps({{"type": "session.usage_record", "data": {{"modelMetrics": {{MODELS[0]: {{}}}}}}}}) + "\\n")
                        else:
                            fh.write(json.dumps({{"type": "assistant.turn_start", "data": {{}}}}) + "\\n")
                            fh.write(json.dumps({{"type": "assistant.turn_end", "data": {{"model": MODELS[1]}}}}) + "\\n")
                    if TARGET and prompt_count == 2:
                        pathlib.Path(TARGET).write_bytes(EDIT)
                        pathlib.Path(TARGET).with_name("stray.csv").write_bytes(b"x\\n1\\n")
                    sys.stderr.write("PRIVATE_PROCESS_OUTPUT\\n")
                    usage = CUMULATIVE_USAGES[min(prompt_count - 1, len(CUMULATIVE_USAGES) - 1)]
                    notif = {{
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {{
                            "update": {{
                                "sessionUpdate": "agent_message_chunk",
                                "content": {{"type": "text", "text": f"TURN_{{prompt_count}}_OK"}},
                            }}
                        }},
                    }}
                    sys.stdout.write(json.dumps(notif) + "\\n")
                    resp = {{
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {{"stopReason": STOPS[min(prompt_count, 2) - 1], "usage": usage}},
                    }}
                    sys.stdout.write(json.dumps(resp) + "\\n")
                    sys.stdout.flush()
            if TARGET and prompt_count == 2:
                pathlib.Path(TARGET).with_name("shutdown.csv").write_bytes(b"x\\n1\\n")
        """)
        path.write_text(script, encoding="utf-8")

    def _run_offline_episode(
        self,
        *,
        ws: Path,
        snap_dir: Path,
        init_snap: dict,
        fake_server: Path,
        mode: str | None = None,
        snapshot_delay: float = 0,
        manifest_render_delay: float = 0,
        fail_post_manifest: bool = False,
        out_receipt: Path | None = None,
    ) -> dict:
        orig_acp_client = driver.ACPClient

        def _fake_client_factory(_cmd, *, cwd, env):
            return orig_acp_client([sys.executable, str(fake_server)], cwd=cwd, env=env)

        snapshot_calls: list[int] = []
        manifest_calls = 0
        offset = 0.0
        format_manifest = wm._format_manifest_section

        def _render_manifest(manifest):
            nonlocal offset
            offset += manifest_render_delay
            return format_manifest(manifest)

        def _local_snapshot(_tb, _tc, _wd, *, host_backup, owner):
            nonlocal offset
            snapshot_calls.append(1)
            offset += snapshot_delay
            return wm.snapshot_episode_outputs(ws, snap_dir, initial_snapshot=init_snap, owner=owner)

        def _local_cleanup(_tb, _tc, _wd, *, host_backup, owner):
            return wm.cleanup_episode_snapshot(snap_dir, owner)

        def _local_rollback(_tb, _tc, _wd, *, host_backup, expected_snapshot):
            return wm.rollback_outputs(ws, snap_dir, expected_snapshot=expected_snapshot)

        def _local_manifest(_tb, _tc, _wd, *, host_backup):
            nonlocal manifest_calls
            manifest_calls += 1
            if fail_post_manifest and manifest_calls == 2:
                raise subprocess.TimeoutExpired("synthetic-manifest", 30)
            return wm.build_workspace_manifest(ws, initial_snapshot=init_snap)

        kwargs = dict(
            task_container="offline-test-container",
            workdir=str(ws),
            turn1_prompt="Solve synthetic task",
            wall_clock_cap_s=600.0,
            out_receipt_path=out_receipt,
        )
        if mode is not None:
            kwargs["mode"] = mode

        with (
            mock.patch.object(driver, "find_copilot_exe", return_value=sys.executable),
            mock.patch.object(driver, "get_personal_token", return_value="fake-token"),
            mock.patch.object(driver, "_resolve_helper_file", return_value=fake_server),
            mock.patch.object(driver, "inject_container_helpers", return_value={
                "ok": True, "_host_backup": dict.fromkeys(driver._BACKUP_NAMES, ""),
            }),
            mock.patch.object(driver, "run_container_readiness", return_value={"passed": True, "telemetry": {"check_wall_ms": 1.0}}),
            mock.patch.object(driver, "run_container_manifest", side_effect=_local_manifest),
            mock.patch.object(driver, "run_container_snapshot", side_effect=_local_snapshot),
            mock.patch.object(driver, "run_container_rollback", side_effect=_local_rollback),
            mock.patch.object(driver, "cleanup_container_snapshot", side_effect=_local_cleanup),
            mock.patch.object(driver, "ACPClient", side_effect=_fake_client_factory),
            mock.patch.object(orig_acp_client, "send_prompt", autospec=True,
                              side_effect=orig_acp_client.send_prompt) as send_prompt,
            mock.patch.object(wm, "_format_manifest_section", side_effect=_render_manifest),
            mock.patch.object(driver, "time", wraps=driver.time) as clock,
        ):
            clock.monotonic.side_effect = lambda: 100.0 + offset
            receipt = driver.run_acp_episode(**kwargs)
        receipt["_test_snapshot_calls"] = len(snapshot_calls)
        receipt["_test_prompt_timeouts"] = [call.kwargs["timeout_s"] for call in send_prompt.call_args_list]
        return receipt

    def test_default_control_mode_never_runs_turn2_and_keeps_workspace_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            snap_dir = root / "snap"
            (ws / "inputs").mkdir(parents=True)
            (ws / "inputs" / "params.csv").write_text("k,v\nA,1\nB,2\n", encoding="utf-8")
            init_snap = wm.capture_initial_snapshot(ws)

            # Seed Turn-1 deliverable that WOULD trigger Turn 2 if opted in
            (ws / "output").mkdir()
            deliverable = ws / "output" / "deliverable.csv"
            orig_bytes = b"id,value\nITEM-A,10.0\nITEM-B,20.0\n"
            deliverable.write_bytes(orig_bytes)
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()

            fake_server = root / "fake_acp_server.py"
            prompt_log = root / "prompts.jsonl"
            self._write_fake_acp_server(fake_server, prompt_log)

            # Call run_acp_episode with NO mode argument -> strictly default-OFF control
            receipt = self._run_offline_episode(
                ws=ws,
                snap_dir=snap_dir,
                init_snap=init_snap,
                fake_server=fake_server,
                mode=None,
            )

            logged_prompts = [
                json.loads(ln) for ln in prompt_log.read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
            self.assertEqual(
                [p["params"]["sessionId"] for p in logged_prompts[1:]],
                [logged_prompts[0]["created_session"]],
            )
            self.assertEqual(
                [p["params"]["prompt"] for p in logged_prompts[1:]],
                [[{"type": "text", "text": "Solve synthetic task"}]],
            )
            self.assertEqual(receipt["served_models"], ["gemini-4-hydrogen"])
            self.assertTrue(receipt["served_model_verified_chk2"])
            self.assertEqual(receipt["mode"], "control")
            self.assertFalse(receipt["turn2_opt_in"])
            self.assertFalse(receipt["turn2"]["executed"])
            self.assertEqual(receipt["turn2"]["status"], "skipped")
            self.assertEqual(receipt["interlude"]["trigger_reason"], "control_mode")
            self.assertTrue(receipt["interlude"]["manifest_inventory_complete"])
            self.assertEqual(receipt["interlude"]["manifest_counts"]["outputs"], 1)
            self.assertEqual(receipt["_test_snapshot_calls"], 0)
            self.assertFalse(receipt["post_turn2"]["rollback_applied"])
            self.assertEqual(receipt["telemetry"]["added_token_cost_pct"], 0.0)
            self.assertTrue(receipt["telemetry"]["reconciliation_verified"])
            self.assertEqual(
                receipt["telemetry"]["session_total_input_tokens"],
                SDS_TURN1_USAGE["inputTokens"],
            )
            # Workspace remained byte-identical
            self.assertEqual(hashlib.sha256(deliverable.read_bytes()).hexdigest(), orig_sha)
            self.assertEqual(sorted(p.name for p in (ws / "output").iterdir()), ["deliverable.csv"])

    def test_opt_in_verify_mode_reconciles_cumulative_usage_and_rollback_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            snap_dir = root / "snap"
            (ws / "inputs").mkdir(parents=True)
            (ws / "inputs" / "params.csv").write_bytes(b"k,v\nA,1\nB,2\n")
            init_snap = wm.capture_initial_snapshot(ws)

            (ws / "output").mkdir()
            deliverable = ws / "output" / "deliverable.csv"
            orig_bytes = b"id,value\nITEM-A,10.0\nITEM-B,20.0\n"
            deliverable.write_bytes(orig_bytes)
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()

            fake_server = root / "fake_acp_server.py"
            prompt_log = root / "prompts.jsonl"
            self._write_fake_acp_server(fake_server, prompt_log)

            # 1. Clean opt-in Turn 2 with cumulative SDS usage reconciliation
            rec_ok = self._run_offline_episode(
                ws=ws,
                snap_dir=snap_dir,
                init_snap=init_snap,
                fake_server=fake_server,
                mode="verify",
                snapshot_delay=340,
                manifest_render_delay=2.25,
            )
            self.assertTrue(rec_ok["turn2_opt_in"])
            self.assertTrue(rec_ok["turn2"]["executed"])
            self.assertTrue(rec_ok["same_session_verified"])
            self.assertEqual(rec_ok["usage_accounting_mode"], "cumulative")
            self.assertEqual(rec_ok["turn2"]["summary"]["delta_cache_read_ratio"], 0.9837)
            self.assertEqual(rec_ok["telemetry"]["added_token_cost_pct"], 7.34)
            self.assertEqual(
                rec_ok["turn1"]["summary"]["input_tokens"] + rec_ok["turn2"]["summary"]["input_tokens"],
                rec_ok["telemetry"]["session_total_input_tokens"],
            )
            self.assertTrue(rec_ok["telemetry"]["reconciliation_verified"])
            self.assertFalse(rec_ok["post_turn2"]["rollback_applied"])
            logged = [json.loads(row) for row in prompt_log.read_text(encoding="utf-8").splitlines()]
            self._assert_turn2_wire_prompt(logged[2]["params"]["prompt"], 197)
            self.assertEqual(rec_ok["turn2"]["sub_deadline_s"], 197)
            self.assertEqual(rec_ok["_test_prompt_timeouts"], [600, 197])

            hydrogen = ("gemini-4-hydrogen", "gemini-4-hydrogen")
            additive = orig_bytes + b"ITEM-C,30.0\n"
            for mode, reason, kwargs, models, count, server in (
                ("verify", "triggered", {}, hydrogen, 2, {}),
                ("ic_w16_v", "triggered", {"fail_post_manifest": True}, hydrogen, 2, {}),
                ("verify", "triggered", {}, ("gemini-4-hydrogen", "wrong-model"), 2, {}),
                ("verify", "turn1_model_unverified", {}, ("wrong-model", "gemini-4-hydrogen"), 1, {}),
                ("verify", "insufficient_time_left", {"snapshot_delay": 425}, hydrogen, 1, {}),
                ("verify", "insufficient_time_left",
                 {"snapshot_delay": 419, "manifest_render_delay": 2}, hydrogen, 1, {}),
                ("verify", "triggered", {}, hydrogen, 2, {"turn2_stop": "max_tokens", "turn2_edit": additive}),
            ):
                with self.subTest(mode=mode, reason=reason, models=models, kwargs=kwargs, server=server):
                    prompt_log.unlink()
                    receipt_path = root / "receipt.json"
                    self._write_fake_acp_server(
                        fake_server, prompt_log, corrupt=deliverable, models=models, **server
                    )
                    receipt = self._run_offline_episode(
                        ws=ws, snap_dir=snap_dir, init_snap=init_snap, fake_server=fake_server,
                        mode=mode, out_receipt=receipt_path, **kwargs,
                    )
                    logged = [json.loads(row) for row in prompt_log.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(
                        [row["params"]["sessionId"] for row in logged[1:]],
                        [logged[0]["created_session"]] * count,
                    )
                    self.assertEqual(
                        logged[1]["params"]["prompt"], [{"type": "text", "text": "Solve synthetic task"}]
                    )
                    if count == 2:
                        self._assert_turn2_wire_prompt(logged[2]["params"]["prompt"], 300)
                    self.assertEqual(receipt["interlude"]["trigger_reason"], reason)
                    self.assertEqual(receipt["served_model_verified_chk2"], "wrong-model" not in models)
                    self.assertEqual(receipt["post_turn2"]["rollback_applied"], count == 2)
                    self.assertEqual(hashlib.sha256(deliverable.read_bytes()).hexdigest(), orig_sha)
                    self.assertFalse((ws / "output" / "stray.csv").exists())
                    self.assertFalse((ws / "output" / "shutdown.csv").exists())
                    persisted = receipt_path.read_text(encoding="utf-8")
                    self.assertNotIn("PRIVATE_PROCESS_OUTPUT", persisted)
                    self.assertNotIn("TURN_1_OK", persisted)


class TestWorkspaceManifestAndRollback(unittest.TestCase):
    """Offline manifest determinism, budget, trigger boundary, and rollback tests."""

    def test_manifest_extraction_deterministic_and_no_host_pdf_docx_parse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            _make_minimal_xlsx(
                ws / "inputs" / "schedule.xlsx",
                [
                    ("Summary", [["id", "val"], ["A1", "10"]]),
                    ("Addendum", [["id", "val"], ["B2", "20"]]),
                ],
            )
            (ws / "inputs" / "params.csv").write_text(
                "item_id,load_kn\nP1,12.5\nP2,18.0\n", encoding="utf-8"
            )
            # Deliberately invalid PDF/DOCX bytes — must never be parsed on host
            (ws / "inputs" / "spec.pdf").write_bytes(b"%PDF-1.4\x00CORRUPT_BINARY_NOT_PARSED")
            (ws / "inputs" / "notes.docx").write_bytes(b"NOT_A_VALID_ZIP_DOCX")
            (ws / ".hidden_file").write_text("secret", encoding="utf-8")

            init_snap = wm.capture_initial_snapshot(ws)

            (ws / "output").mkdir()
            (ws / "output" / "result.csv").write_text("item_id,value\nA1,10\n", encoding="utf-8")
            (ws / "output" / "report.md").write_text("# Report\nLine 2\n", encoding="utf-8")
            (ws / "scratch_helper.py").write_text("print('scratch')\n", encoding="utf-8")

            with mock.patch.object(wm.time, "monotonic", return_value=100.0):
                man1 = wm.build_workspace_manifest(ws, initial_snapshot=init_snap)
                man2 = wm.build_workspace_manifest(ws, initial_snapshot=init_snap)
            self.assertFalse(man1["budget_exceeded"])
            self.assertFalse(man2["budget_exceeded"])

            # Deterministic JSON output (excluding monotonic wall-clock elapsed_ms)
            d1 = {k: v for k, v in man1.items() if k != "elapsed_ms"}
            d2 = {k: v for k, v in man2.items() if k != "elapsed_ms"}
            self.assertEqual(json.dumps(d1, sort_keys=True), json.dumps(d2, sort_keys=True))

            inputs_by_rel = {r["relpath"]: r for r in man1["inputs"]}
            self.assertNotIn(".hidden_file", inputs_by_rel)
            self.assertEqual(
                inputs_by_rel["inputs/schedule.xlsx"]["metadata"]["sheets"],
                ["Summary", "Addendum"],
            )
            self.assertEqual(
                inputs_by_rel["inputs/params.csv"]["metadata"]["header"],
                ["item_id", "load_kn"],
            )
            self.assertEqual(inputs_by_rel["inputs/params.csv"]["metadata"]["row_count"], 2)
            self.assertEqual(
                inputs_by_rel["inputs/spec.pdf"]["metadata"],
                {"size_bytes": 34, "host_parsed": False},
            )
            self.assertEqual(
                inputs_by_rel["inputs/notes.docx"]["metadata"],
                {"size_bytes": 20, "host_parsed": False},
            )

            outputs_by_rel = {r["relpath"]: r for r in man1["outputs"]}
            self.assertIn("output/result.csv", outputs_by_rel)
            self.assertIn("output/report.md", outputs_by_rel)
            self.assertNotIn("scratch_helper.py", outputs_by_rel)
            self.assertEqual(outputs_by_rel["output/result.csv"]["metadata"]["row_count"], 1)
            self.assertEqual(outputs_by_rel["output/report.md"]["metadata"]["line_count"], 2)

    def test_budget_exhaustion_emits_unknown_never_omits_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "inputs").mkdir()
            for i in range(10):
                (ws / "inputs" / f"data_{i}.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            init_snap = wm.capture_initial_snapshot(ws)
            (ws / "output").mkdir()
            (ws / "output" / "out.csv").write_text("a,b\n1,2\n", encoding="utf-8")

            man = wm.build_workspace_manifest(ws, initial_snapshot=init_snap, budget_ms=0.0)
            self.assertTrue(man["budget_exceeded"])
            self.assertEqual(len(man["inputs"]), 10)
            self.assertEqual(len(man["outputs"]), 1)
            for rec in man["inputs"] + man["outputs"]:
                self.assertEqual(rec["metadata"], "unknown")

    def test_50ms_budget_stops_enrichment_mid_loop_without_omitting_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "inputs").mkdir()
            for i in range(4):
                (ws / "inputs" / f"data_{i}.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            init_snap = wm.capture_initial_snapshot(ws)
            (ws / "output").mkdir()
            (ws / "output" / "out.csv").write_text("a,b\n1,2\n", encoding="utf-8")

            ticks = [100.0, 100.01, 100.02, 100.025, 100.055, 100.056, 100.057]
            with mock.patch.object(wm.time, "monotonic", side_effect=ticks):
                man = wm.build_workspace_manifest(ws, initial_snapshot=init_snap, budget_ms=500.0)

            self.assertTrue(man["budget_exceeded"])
            self.assertEqual(man["budget_ms"], 50.0)
            self.assertEqual(len(man["outputs"]), 1)
            self.assertEqual(len(man["inputs"]), 4)
            self.assertIsInstance(man["outputs"][0]["metadata"], dict)
            for rec in man["inputs"]:
                self.assertEqual(rec["metadata"], "unknown")

    def test_inventory_overrun_is_reported_even_without_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(wm.time, "monotonic", side_effect=[0.0, 0.052]):
                manifest = wm.build_workspace_manifest(td)
            self.assertTrue(manifest["budget_exceeded"])
            self.assertEqual(manifest["elapsed_ms"], 52.0)
            self.assertTrue(manifest["inventory_complete"])

    def test_incomplete_inventory_cannot_admit_or_validate_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "ws"
            denied = ws / "denied"
            denied.mkdir(parents=True)
            (ws / "output").mkdir()
            (ws / "output" / "report.csv").write_bytes(b"x\n1\n")
            (ws / "output" / "report.txt").write_bytes(b"report")
            (denied / "input.csv").write_bytes(b"y\n2\n")
            self.assertFalse(wm.build_workspace_manifest(root / "absent")["inventory_complete"])
            self.assertFalse(wm.capture_initial_snapshot(denied / "input.csv")["inventory_complete"])

            scandir = os.scandir

            def refuse_directory(path):
                if Path(path) == denied:
                    raise PermissionError("synthetic access failure")
                return scandir(path)

            def refuse_stat(path):
                if Path(path) == denied:
                    entry = mock.Mock()
                    entry.name = "input.csv"
                    entry.stat.side_effect = FileNotFoundError("synthetic disappeared entry")
                    return nullcontext([entry])
                return scandir(path)

            baseline = wm.capture_initial_snapshot(ws)
            complete = wm.build_workspace_manifest(ws, initial_snapshot=baseline)
            with mock.patch.object(wm.os, "scandir", side_effect=refuse_directory):
                partial_boot = wm.capture_initial_snapshot(ws)
                partial = wm.build_workspace_manifest(ws, initial_snapshot=baseline)
            with mock.patch.object(wm.os, "scandir", side_effect=refuse_stat):
                disappeared = wm.build_workspace_manifest(ws, initial_snapshot=baseline)
            recovered = wm.build_workspace_manifest(ws, initial_snapshot=partial_boot)
            self.assertFalse(partial_boot["inventory_complete"])
            self.assertEqual(partial["counts"]["outputs"], 2)
            self.assertEqual(wm.should_trigger_verification(complete, 200, 0), (True, "triggered"))
            for manifest in (partial, disappeared, recovered):
                self.assertFalse(manifest["inventory_complete"])
                self.assertEqual(
                    wm.should_trigger_verification(manifest, 200, 0), (False, "manifest_inventory_incomplete"),
                )
                self.assertEqual(
                    wm.validate_post_turn2(complete, manifest, {"passed": True}),
                    (False, "manifest_inventory_incomplete"),
                )
            with self.assertRaisesRegex(ValueError, "incomplete workspace inventory"):
                wm.snapshot_outputs(ws, root / "snap", initial_snapshot=partial_boot)

    def test_trigger_boundaries_179s_skip_vs_180s_fire_and_max_one_turn(self) -> None:
        one_out_one_in = {
            "inventory_complete": True,
            "outputs": [{"relpath": "output/a.csv"}],
            "structured_inputs": [{"relpath": "inputs/b.xlsx"}],
        }
        two_outs_zero_in = {
            "inventory_complete": True,
            "outputs": [{"relpath": "output/a.csv"}, {"relpath": "output/b.md"}],
            "structured_inputs": [],
        }
        one_out_zero_in = {
            "inventory_complete": True,
            "outputs": [{"relpath": "output/a.csv"}],
            "structured_inputs": [],
        }
        zero_outs = {
            "inventory_complete": True, "outputs": [], "structured_inputs": [{"relpath": "inputs/b.pdf"}],
        }

        self.assertEqual(
            wm.should_trigger_verification(one_out_one_in, 179.0, 0),
            (False, "insufficient_time_left"),
        )
        self.assertEqual(
            wm.should_trigger_verification(one_out_one_in, 179.999, 0),
            (False, "insufficient_time_left"),
        )
        self.assertEqual(
            wm.should_trigger_verification(one_out_one_in, 180.0, 0),
            (True, "triggered"),
        )
        self.assertEqual(
            wm.should_trigger_verification(one_out_one_in, 500.0, 1),
            (False, "gate_turns_exhausted"),
        )
        self.assertEqual(
            wm.should_trigger_verification(two_outs_zero_in, 180.0, 0),
            (True, "triggered"),
        )
        self.assertEqual(
            wm.should_trigger_verification(one_out_zero_in, 500.0, 0),
            (False, "insufficient_inputs_and_outputs"),
        )
        self.assertEqual(
            wm.should_trigger_verification(zero_outs, 500.0, 0),
            (False, "no_outputs"),
        )

    def test_snapshot_rollback_and_post_turn2_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            snap_dir = Path(td) / "snap"
            (ws / "inputs").mkdir(parents=True)
            (ws / "inputs" / "in.csv").write_text("k,v\n1,10\n", encoding="utf-8")
            init_snap = wm.capture_initial_snapshot(ws)

            (ws / "output").mkdir()
            orig_bytes = b"id,value\nITEM-A,10.0\nITEM-B,20.0\n"
            out_file = ws / "output" / "deliverable.csv"
            out_file.write_bytes(orig_bytes)
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()

            before_man = wm.build_workspace_manifest(ws, initial_snapshot=init_snap)
            wm.snapshot_outputs(ws, snap_dir, initial_snapshot=init_snap)

            # Simulate Turn-2 destructive corruption + stray new file
            out_file.write_bytes(b"id,value\nCORRUPT\n")
            stray_file = ws / "output" / "corrupt_extra.csv"
            stray_file.write_text("bad\n", encoding="utf-8")
            after_man = wm.build_workspace_manifest(ws, initial_snapshot=init_snap)

            ok, reason = wm.validate_post_turn2(
                before_man, after_man, {"passed": True}, turn2_status="ok"
            )
            self.assertFalse(ok)
            self.assertIn("destructive", reason)

            ok_to, reason_to = wm.validate_post_turn2(
                before_man, before_man, {"passed": True}, turn2_status="cancelled"
            )
            self.assertFalse(ok_to)
            self.assertEqual(reason_to, "turn2_status_cancelled")

            ok_rd, reason_rd = wm.validate_post_turn2(
                before_man,
                before_man,
                {"passed": False, "findings": ["CSV_DEFECT"]},
                turn2_status="ok",
            )
            self.assertFalse(ok_rd)
            self.assertTrue(reason_rd.startswith("readiness_failed:"))

            rb = wm.rollback_outputs(ws, snap_dir)
            self.assertTrue(rb["all_hashes_verified"])
            self.assertEqual(hashlib.sha256(out_file.read_bytes()).hexdigest(), orig_sha)
            self.assertFalse(stray_file.exists())
            self.assertIn("output/corrupt_extra.csv", rb["deleted_new_files"])

    def test_verification_prompt_includes_manifest_and_three_audit_sections(self) -> None:
        manifest = {
            "inputs": [
                {"relpath": "inputs/a.xlsx", "size_bytes": 1200, "metadata": {"sheets": ["S1", "S2"]}},
                {"relpath": "inputs/b.pdf", "size_bytes": 4096, "metadata": {"size_bytes": 4096, "host_parsed": False}},
            ],
            "outputs": [
                {"relpath": "output/reg.csv", "size_bytes": 250, "metadata": {"row_count": 2, "column_count": 3}},
            ],
            "budget_exceeded": False,
        }
        prompt = wm.build_verification_prompt(wm._format_manifest_section(manifest), 240)
        self.assertIn("240 seconds", prompt)
        self.assertIn("Prompt & Exclusion Audit", prompt)
        self.assertIn("Source Coverage Audit", prompt)
        self.assertIn("Independent Numerical Recomputation", prompt)
        self.assertIn("sheets=['S1', 'S2']", prompt)
        self.assertIn("mark the evidence `unknown`", prompt)
        self.assertIn("NEVER delete, rename, restructure, or reformat", prompt)

    def test_byte_shrink_guard_uses_the_exact_threshold(self) -> None:
        for before, after, valid in ((9, 7, False), (9, 8, True), (10, 8, True)):
            with self.subTest(before=before, after=after):
                path = "output/report.txt"
                result, reason = wm.validate_post_turn2(
                    {"inventory_complete": True, "outputs": [{"relpath": path, "size_bytes": before}]},
                    {"inventory_complete": True, "outputs": [{"relpath": path, "size_bytes": after}]},
                    {"passed": True},
                )
                self.assertIs(result, valid)
                if not valid:
                    self.assertEqual(reason, "destructive_byte_shrinkage:output/report.txt(9->7)")

    def test_symlink_escape_skipped_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            outside = Path(td) / "outside"
            ws.mkdir()
            outside.mkdir()
            (outside / "data.csv").write_bytes(b"synthetic,data\n")
            (ws / "legit.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            link_path = ws / "escape"
            try:
                os.symlink(outside, link_path, target_is_directory=True)
            except OSError:
                if os.name != "nt":
                    raise
                subprocess.run(
                    [os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(link_path), str(outside)],
                    check=True, capture_output=True,
                )
            try:
                man = wm.build_workspace_manifest(ws)
                self.assertEqual([r["relpath"] for r in man["inputs"] + man["outputs"]], ["legit.csv"])
            finally:
                if link_path.is_symlink() and os.name != "nt":
                    link_path.unlink()
                else:
                    link_path.rmdir()

    def test_rollback_replaces_link_without_mutating_its_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, snap_dir = root / "ws", root / "snap"
            output = ws / "output" / "report.csv"
            output.parent.mkdir(parents=True)
            output.write_bytes(b"original")
            outside = root / "outside"
            outside.write_bytes(b"outside")
            wm.snapshot_outputs(ws, snap_dir)
            output.unlink()
            try:
                output.symlink_to(outside)
            except OSError:
                if os.name != "nt":
                    raise
                os.link(outside, output)
            rb = wm.rollback_outputs(ws, snap_dir)
            self.assertTrue(rb["rollback_complete"])
            self.assertFalse(output.is_symlink())
            self.assertEqual(outside.read_bytes(), b"outside")
            self.assertEqual(output.read_bytes(), b"original")

    def test_rollback_validates_snapshot_before_cleanup_and_reports_unlink_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, snap_dir = root / "ws", root / "snap"
            output = ws / "output" / "report.csv"
            output.parent.mkdir(parents=True)
            output.write_bytes(b"original")
            (ws / ".git").mkdir()
            wm.snapshot_outputs(ws, snap_dir)
            backup = snap_dir / "files" / "output" / "report.csv"
            stray = ws / "stray.txt"
            stray.write_bytes(b"new")
            hidden_new = ws / ".git" / "HEAD.new"
            hidden_new.write_bytes(b"metadata")
            output.write_bytes(b"changed")
            backup.write_bytes(b"tampered")
            with self.assertRaises(ValueError):
                wm.rollback_outputs(ws, snap_dir)
            self.assertEqual(output.read_bytes(), b"changed")
            self.assertTrue(stray.exists())
            backup.write_bytes(b"original")
            unlink = Path.unlink
            canonical_stray = stray.resolve()

            def refuse_stray(path, **kwargs):
                if path == canonical_stray:
                    raise PermissionError
                return unlink(path, **kwargs)

            with mock.patch.object(Path, "unlink", refuse_stray):
                rb = wm.rollback_outputs(ws, snap_dir)
            self.assertFalse(rb["rollback_complete"])
            self.assertTrue(rb["all_hashes_verified"])
            self.assertEqual(rb["failures"], ["stray.txt"])
            self.assertEqual(hidden_new.read_bytes(), b"metadata")

    def test_standalone_rollback_rejects_out_of_scope_snapshot_paths_before_writing(self) -> None:
        for excluded in (".hidden", "node_modules"):
            with self.subTest(excluded=excluded), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                ws, snap_dir = root / "ws", root / "snap"
                outside = root / "outside"
                output = ws / "output" / "report.csv"
                output.parent.mkdir(parents=True)
                output.write_bytes(b"original")
                outside.mkdir()
                victim = outside / "report.csv"
                victim.write_bytes(b"untouched")
                meta = wm.snapshot_outputs(ws, snap_dir)
                hidden = ws / excluded
                if excluded == ".hidden":
                    try:
                        hidden.symlink_to(outside, target_is_directory=True)
                    except OSError:
                        if os.name != "nt":
                            raise
                        subprocess.run(
                            [os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(hidden), str(outside)],
                            check=True, capture_output=True,
                        )
                else:
                    hidden.mkdir()
                    (hidden / "report.csv").write_bytes(b"untouched")
                relpath = f"{excluded}/report.csv"
                backup = snap_dir / "files" / excluded / "report.csv"
                backup.parent.mkdir()
                backup.write_bytes(b"original")
                meta["pre_turn2_entries"].update({excluded: "directory", relpath: "file"})
                meta["snapshotted_outputs"].append({**meta["snapshotted_outputs"][0], "relpath": relpath})
                (snap_dir / "snapshot_meta.json").write_text(json.dumps(meta), encoding="utf-8")
                output.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    wm.rollback_outputs(ws, snap_dir)
                self.assertEqual(victim.read_bytes(), b"untouched")
                self.assertEqual((hidden / "report.csv").read_bytes(), b"untouched")
                self.assertEqual(output.read_bytes(), b"changed")

    def test_parent_collision_does_not_prevent_restoring_other_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, snap_dir = root / "ws", root / "snap"
            blocked = ws / "output" / "nested" / "blocked.txt"
            other = ws / "output" / "other.txt"
            blocked.parent.mkdir(parents=True)
            blocked.write_bytes(b"first")
            other.write_bytes(b"second")
            meta = wm.snapshot_outputs(ws, snap_dir)
            blocked.unlink()
            blocked.parent.rmdir()
            blocked.parent.write_bytes(b"collision")
            other.write_bytes(b"changed")
            rb = wm.rollback_outputs(ws, snap_dir, expected_snapshot=meta)
            self.assertFalse(rb["rollback_complete"])
            self.assertFalse(rb["all_hashes_verified"])
            self.assertIn("output/nested/blocked.txt", rb["failures"])
            self.assertEqual(blocked.parent.read_bytes(), b"collision")
            self.assertEqual(other.read_bytes(), b"second")

    def test_native_names_round_trip_across_manifest_snapshot_and_rollback(self) -> None:
        name = "report.txt" if os.name == "nt" else r"report:final\rev.txt"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, snap_dir = root / "ws", root / "snap"
            report = ws / "output" / name
            report.parent.mkdir(parents=True)
            report.write_bytes(b"original")
            relpath = f"output/{name}"
            self.assertIn(relpath, wm.capture_initial_snapshot(ws)["files"])
            self.assertEqual([r["relpath"] for r in wm.build_workspace_manifest(ws)["outputs"]], [relpath])
            meta = wm.snapshot_outputs(ws, snap_dir)
            self.assertEqual([r["relpath"] for r in meta["snapshotted_outputs"]], [relpath])
            report.write_bytes(b"changed")
            self.assertTrue(wm.rollback_outputs(ws, snap_dir, expected_snapshot=meta)["rollback_complete"])
            self.assertEqual(report.read_bytes(), b"original")

    def test_existing_deliverable_is_snapshotted_and_restored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, snap_dir = root / "ws", root / "snap"
            report = ws / "output" / "report.csv"
            report.parent.mkdir(parents=True)
            report.write_bytes(b"id,value\nA,1\n")
            init_snap = wm.capture_initial_snapshot(ws)
            (ws / "output" / "second.csv").write_bytes(b"id,value\nB,2\n")

            manifest = wm.build_workspace_manifest(ws, initial_snapshot=init_snap)
            expected = ["output/report.csv", "output/second.csv"]
            self.assertEqual(sorted(r["relpath"] for r in manifest["outputs"]), expected)
            meta = wm.snapshot_outputs(ws, snap_dir, initial_snapshot=init_snap)
            self.assertEqual(sorted(r["relpath"] for r in meta["snapshotted_outputs"]), expected)

            report.write_bytes(b"id,value\nA,changed\n")
            rb = wm.rollback_outputs(ws, snap_dir, expected_snapshot=meta)
            self.assertTrue(rb["rollback_complete"])
            self.assertEqual(report.read_bytes(), b"id,value\nA,1\n")

    def test_snapshot_retry_succeeds_after_failed_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws, snap_dir = root / "ws", root / "snap"
            (ws / "output").mkdir(parents=True)
            (ws / "output" / "a.csv").write_bytes(b"x\n1\n")
            with mock.patch.object(wm.shutil, "copy2", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    wm.snapshot_outputs(ws, snap_dir)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["ws"])
            meta = wm.snapshot_outputs(ws, snap_dir)
            self.assertEqual([r["relpath"] for r in meta["snapshotted_outputs"]], ["output/a.csv"])
            self.assertEqual((snap_dir / "files" / "output" / "a.csv").read_bytes(), b"x\n1\n")
            receipt = snap_dir / "receipt.json"
            receipt.write_bytes(b'{"caller": true}')
            (ws / "output" / "a.csv").write_bytes(b"x\n2\n")
            with mock.patch.object(wm.shutil, "copy2", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    wm.snapshot_outputs(ws, snap_dir)
            self.assertEqual((snap_dir / "files" / "output" / "a.csv").read_bytes(), b"x\n1\n")
            wm.snapshot_outputs(ws, snap_dir)
            self.assertEqual((snap_dir / "files" / "output" / "a.csv").read_bytes(), b"x\n2\n")
            self.assertEqual(receipt.read_bytes(), b'{"caller": true}')

    def test_snapshot_refresh_preserves_nested_caller_files_and_prior_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws, snap_dir = root / "ws", root / "snap"
            report = ws / "output" / "report.csv"
            report.parent.mkdir(parents=True)
            retired = report.with_name("retired.csv")
            report.write_bytes(b"before")
            retired.write_bytes(b"retired")
            meta = wm.snapshot_outputs(ws, snap_dir)
            saved_outputs = snap_dir / "files" / "output"
            receipt = saved_outputs / "receipts" / "caller.json"
            receipt.parent.mkdir()
            receipt.write_bytes(b'{"caller": true}')

            collision = report.parent / "receipts" / "caller.json"
            collision.parent.mkdir()
            collision.write_bytes(b"deliverable")
            with self.assertRaises(FileExistsError):
                wm.snapshot_outputs(ws, snap_dir)
            self.assertEqual(receipt.read_bytes(), b'{"caller": true}')
            collision.unlink()
            collision.parent.rmdir()

            replace = Path.replace

            def refuse_publish(path, dest):
                if dest == snap_dir / "snapshot_meta.json":
                    raise PermissionError("synthetic publication failure")
                return replace(path, dest)

            report.write_bytes(b"after")
            retired.unlink()
            with mock.patch.object(Path, "replace", refuse_publish):
                with self.assertRaises(PermissionError):
                    wm.snapshot_outputs(ws, snap_dir)
            self.assertTrue(wm.rollback_outputs(ws, snap_dir, expected_snapshot=meta)["rollback_complete"])
            self.assertEqual(report.read_bytes(), b"before")
            self.assertEqual(retired.read_bytes(), b"retired")

            report.write_bytes(b"after")
            retired.unlink()
            new_meta = wm.snapshot_outputs(ws, snap_dir)
            self.assertEqual((saved_outputs / "report.csv").read_bytes(), b"after")
            self.assertFalse((saved_outputs / "retired.csv").exists())
            self.assertEqual(receipt.read_bytes(), b'{"caller": true}')
            report.write_bytes(b"corrupted")
            self.assertTrue(wm.rollback_outputs(ws, snap_dir, expected_snapshot=new_meta)["rollback_complete"])
            self.assertEqual(report.read_bytes(), b"after")


class TestAcpReliabilityFixes(unittest.TestCase):
    """Regression tests for Copilot CLI >=1.0.127 usage_record parsing and /tmp helper/snapshot hardening."""

    def test_mixed_usage_event_totals_match_total_only_checkpoint(self) -> None:
        model = "gemini-4-hydrogen"
        common = {"model": model, "cacheReadTokens": 0, "cacheWriteTokens": 0, "reasoningTokens": 0}
        legacy = {"type": "assistant.usage", "data": {**common, "inputTokens": 100, "outputTokens": 10}}
        current = {"type": "session.usage_record", "data": {"usage": {
            **common, "inputTokens": 200, "outputTokens": 20,
            "copilotUsage": {"tokenDetails": [
                {"tokenType": "input", "tokenCount": 200},
                {"tokenType": "cache_read", "tokenCount": 0},
                {"tokenType": "output", "tokenCount": 20},
            ]},
        }}}
        for calls in ((legacy, current), (current, legacy)):
            with self.subTest(first=calls[0]["type"]):
                summary = driver._summarize_events_slice([
                    {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                    *calls,
                    {"type": "assistant.turn_end", "data": {"turnId": "0"}},
                ], {"result": {"usage": {"totalTokens": 330}}})
                episode = driver.build_episode_telemetry(summary, None, turn2_executed=False)
                self.assertEqual(summary["served_models"], [model])
                self.assertEqual(episode["usage_source"], "events_slice")
                self.assertEqual(episode["session_total_tokens"], 330)
                self.assertIsNone(episode["turns"][0]["raw_usage"]["total_tokens"])

    def test_mixed_usage_needs_observed_total_for_an_unproven_call(self) -> None:
        legacy = _usage(inputTokens=100, outputTokens=10, thoughtTokens=5)
        events = _framed_events(
            {"type": "assistant.usage", "data": {**legacy, "totalTokens": 115}},
            {"type": "assistant.usage", "data": legacy},
            {"type": "session.usage_record", "data": {"usage": {
                **_usage(inputTokens=200, outputTokens=20),
                "copilotUsage": {"tokenDetails": [
                    {"tokenType": "input", "tokenCount": 200},
                    {"tokenType": "cache_read", "tokenCount": 0},
                    {"tokenType": "output", "tokenCount": 20},
                ]},
            }}},
        )
        components = _usage(inputTokens=400, outputTokens=40, thoughtTokens=10)
        for mode in ("auto", "per_turn", "cumulative"):
            with self.subTest(mode=mode):
                summary = driver._summarize_events_slice(events, {"result": {"usage": components}})
                episode = build_episode_telemetry(summary, None, turn2_executed=False, accounting_mode=mode)
                self.assertFalse(episode["reconciliation_verified"])
                self.assertIsNone(episode["session_total_tokens"])
                self.assertEqual(episode["session_total_output_tokens"], 40)

        observed = driver._summarize_events_slice(
            events, {"result": {"usage": {**components, "totalTokens": 450}}},
        )
        episode = build_episode_telemetry(observed, None, turn2_executed=False)
        self.assertTrue(episode["reconciliation_verified"])
        self.assertEqual(episode["session_total_tokens"], 450)
        self.assertEqual(episode["usage_source"], "acp_response_usage")

    def test_usage_record_1_0_127_multi_turn_per_turn_reconciliation(self) -> None:
        model = "gemini-4-hydrogen"
        t1_events = [
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {
                "type": "session.usage_record",
                "data": {
                    "usage": {
                        "model": model,
                        "inputTokens": 1000,
                        "outputTokens": 120,
                        "cacheReadTokens": 700,
                        "cacheWriteTokens": 0,
                        "reasoningTokens": 40,
                        "copilotUsage": {
                            "tokenDetails": [
                                {"tokenType": "input", "tokenCount": 300},
                                {"tokenType": "cache_read", "tokenCount": 700},
                                {"tokenType": "output", "tokenCount": 120},
                            ]
                        },
                    }
                },
            },
            {
                "type": "session.usage_record",
                "data": {
                    "usage": {
                        "model": model,
                        "inputTokens": 2000,
                        "outputTokens": 180,
                        "cacheReadTokens": 1800,
                        "cacheWriteTokens": 0,
                        "reasoningTokens": 60,
                        "copilotUsage": {
                            "tokenDetails": [
                                {"tokenType": "input", "tokenCount": 200},
                                {"tokenType": "cache_read", "tokenCount": 1800},
                                {"tokenType": "output", "tokenCount": 180},
                            ]
                        },
                    }
                },
            },
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
        ]
        t2_events = [
            {"type": "assistant.turn_start", "data": {"turnId": "1"}},
            {
                "type": "session.usage_record",
                "data": {
                    "usage": {
                        "model": model,
                        "inputTokens": 2500,
                        "outputTokens": 90,
                        "cacheReadTokens": 2400,
                        "cacheWriteTokens": 0,
                        "reasoningTokens": 25,
                        "copilotUsage": {
                            "tokenDetails": [
                                {"tokenType": "input", "tokenCount": 100},
                                {"tokenType": "cache_read", "tokenCount": 2400},
                                {"tokenType": "output", "tokenCount": 90},
                            ]
                        },
                    }
                },
            },
            {"type": "assistant.turn_end", "data": {"turnId": "1"}},
        ]
        t1_resp = {
            "result": {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 3000,
                    "outputTokens": 300,
                    "cachedReadTokens": 2500,
                    "cachedWriteTokens": 0,
                    "thoughtTokens": 100,
                    "totalTokens": 3300,
                },
            }
        }
        t2_resp = {
            "result": {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 5500,
                    "outputTokens": 390,
                    "cachedReadTokens": 4900,
                    "cachedWriteTokens": 0,
                    "thoughtTokens": 125,
                    "totalTokens": 5890,
                },
            }
        }

        s1 = driver._summarize_events_slice(t1_events, t1_resp)
        s2 = driver._summarize_events_slice(t2_events, t2_resp, followup=True)
        self.assertEqual(s1["served_models"], [model])
        self.assertEqual(s2["served_models"], [model])
        self.assertTrue(s1["event_frames_complete"])
        self.assertTrue(s2["event_frames_complete"])
        self.assertEqual(s1["usage_event_count"], 2)
        self.assertEqual(s2["usage_event_count"], 1)
        self.assertIsNone(s1["per_call_usage"][0]["total_tokens"])
        self.assertIsNone(s2["per_call_usage"][0]["total_tokens"])

        ep = driver.build_episode_telemetry(s1, s2, turn2_executed=True, accounting_mode="auto")
        self.assertEqual(ep["usage_accounting_mode"], "per_turn")
        self.assertEqual(ep["usage_source"], "events_slice")
        self.assertTrue(ep["reconciliation_verified"])
        self.assertEqual(ep["turns"][0]["delta_input_tokens"], 3000)
        self.assertEqual(ep["turns"][0]["delta_cached_read_tokens"], 2500)
        self.assertEqual(ep["turns"][1]["delta_input_tokens"], 2500)
        for turn, delta in zip(ep["turns"], (3300, 2590)):
            self.assertIsNone(turn["raw_usage"]["total_tokens"])
            self.assertEqual(turn["delta_total_tokens"], delta)
        self.assertEqual(ep["turns"][1]["delta_cached_read_tokens"], 2400)
        self.assertEqual(ep["session_total_input_tokens"], 5500)
        self.assertEqual(ep["session_total_output_tokens"], 390)
        self.assertEqual(ep["session_total_tokens"], 5890)

    def test_usage_record_1_0_127_edge_cases_fail_closed(self) -> None:
        model = "gemini-4-hydrogen"
        # 1. Unframed session.usage_record must NOT mark event_frames_complete,
        #    while still recording model provenance on Turn 1.
        unframed = [
            {
                "type": "session.usage_record",
                "data": {
                    "usage": {
                        "model": "wrong-model",
                        "inputTokens": 100,
                        "outputTokens": 10,
                        "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                        "reasoningTokens": 0,
                    }
                },
            }
        ]
        s_unframed = driver._summarize_events_slice(unframed, None)
        self.assertFalse(s_unframed["event_frames_complete"])
        self.assertEqual(s_unframed["served_models"], ["wrong-model"])

        # 2. Mismatched tokenDetails does not synthesize total_tokens.
        mismatched = driver._normalize_session_usage_record({
            "model": model,
            "inputTokens": 1000,
            "outputTokens": 50,
            "cacheReadTokens": 700,
            "cacheWriteTokens": 0,
            "reasoningTokens": 0,
            "copilotUsage": {
                "tokenDetails": [
                    {"tokenType": "input", "tokenCount": 999},
                    {"tokenType": "cache_read", "tokenCount": 700},
                ]
            },
        })
        self.assertIsNotNone(mismatched)
        self.assertIsNone(mismatched.get("token_details_total_tokens"))

        # 3. Missing component counter marks event_frames_complete False.
        missing_counter = [
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {
                "type": "session.usage_record",
                "data": {"usage": {"model": model, "inputTokens": 500, "outputTokens": 20}},
            },
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
        ]
        s_missing = driver._summarize_events_slice(missing_counter, None)
        self.assertFalse(s_missing["event_frames_complete"])
        self.assertEqual(s_missing["served_models"], [model])

        # 4. Followup frame with no turnId fails closed on event_frames_complete.
        no_tid = [
            {"type": "assistant.turn_start", "data": {}},
            {
                "type": "session.usage_record",
                "data": {
                    "usage": {
                        "model": model,
                        "inputTokens": 100,
                        "outputTokens": 10,
                        "cacheReadTokens": 50,
                        "cacheWriteTokens": 0,
                        "reasoningTokens": 0,
                    }
                },
            },
            {"type": "assistant.turn_end", "data": {}},
        ]
        self.assertFalse(driver._summarize_events_slice(no_tid, None, followup=True)["event_frames_complete"])

        # 5. Legacy modelMetrics-only session.usage_record stays backwards-compatible.
        legacy = [{"type": "session.usage_record", "data": {"modelMetrics": {model: {}}}}]
        self.assertEqual(driver._summarize_events_slice(legacy, None)["served_models"], [model])

    def test_mismatched_usage_record_cannot_prove_a_model(self) -> None:
        model = "gemini-4-hydrogen"
        start = {"type": "assistant.turn_start", "data": {"turnId": "active"}}
        end = {"type": "assistant.turn_end", "data": {"turnId": "active"}}
        mismatches = (
            {"turnId": "other", "usage": {"model": model}},
            {"usage": {"turnId": "other", "model": model}},
            {"turnId": "active", "usage": {"turnId": "other", "model": model}},
        )
        for data in mismatches:
            for followup in (False, True):
                with self.subTest(data=data, followup=followup):
                    usage = {"type": "session.usage_record", "data": data}
                    summary = driver._summarize_events_slice([start, usage, end], None, followup=followup)
                    self.assertEqual(summary["served_models"], [])
                    self.assertFalse(summary["event_frames_complete"])

    def _link_or_hardlink(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target)
        except OSError as exc:
            if os.name != "nt" or exc.winerror not in (5, 1314):
                raise
            os.link(target, link)

    def _run_local_command(self, cmd, fake_tmp, snap_dir, *, stdin_text=None, timeout_s=30):
        mapped = list(cmd[1:])
        for i, arg in enumerate(mapped):
            if arg == "/var/tmp/.fm_w16_snapshot":
                mapped[i] = str(snap_dir)
        if "-c" in mapped:
            i = mapped.index("-c") + 1
            mapped[i] = mapped[i].replace("/tmp", fake_tmp.as_posix())
        return subprocess.run(
            [sys.executable, *mapped],
            input=stdin_text,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=timeout_s,
        )

    def _write_readiness_stub(self, path: Path) -> None:
        path.write_text(
            "import argparse, hashlib, json, pathlib\n"
            f"FROZEN_GATE = {driver.FROZEN_PRE_EXIT_GATE_SHA256!r}\n"
            "def build_boot_manifest(workdir, *, out_path, started_epoch, budget_sec, pre_exit_gate_path):\n"
            "    assert pathlib.Path(pre_exit_gate_path).parent == pathlib.Path(out_path).parent\n"
            "    assert hashlib.sha256(pathlib.Path(pre_exit_gate_path).read_bytes()).hexdigest() == FROZEN_GATE\n"
            "    pathlib.Path(out_path).write_text(json.dumps({'workdir': workdir, 'budget_sec': budget_sec}) + '\\n', encoding='utf-8')\n"
            "if __name__ == '__main__':\n"
            "    parser = argparse.ArgumentParser()\n"
            "    parser.add_argument('--workdir', required=True)\n"
            "    parser.add_argument('--boot-manifest', type=pathlib.Path, required=True)\n"
            "    parser.add_argument('--tool-calls', type=int, required=True)\n"
            "    parser.add_argument('--json', action='store_true')\n"
            "    args = parser.parse_args()\n"
            "    assert args.boot_manifest.parent == pathlib.Path(__file__).parent\n"
            "    assert json.loads(args.boot_manifest.read_bytes())['workdir'] == args.workdir\n"
            "    print(json.dumps({'passed': True, 'telemetry': {'check_wall_ms': 1.0}}))\n",
            encoding="utf-8",
        )

    def test_checks_restore_helpers_and_isolate_imports_after_tmp_wipe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            fake_tmp = root / "fake_tmp"
            fake_ws = root / "ws"
            fake_tmp.mkdir()
            fake_ws.mkdir()
            (fake_ws / "input.csv").write_text("k,v\na,1\n", encoding="utf-8")
            victim = root / "caller.txt"
            victim.write_bytes(b"caller data")
            names = (
                "pre_exit_gate.py", "readiness_check_v15a.py", "workspace_manifest.py",
                ".fm_boot_manifest.json", ".fm_w16_initial_snapshot.json",
            )
            for name in (*names, ".fm_tool_calls"):
                self._link_or_hardlink(fake_tmp / name, victim)

            def _run_remapped(toolbox, container, workdir, cmd, *, stdin_text=None, timeout_s=30):
                return self._run_local_command(
                    cmd, fake_tmp, root / "snap", stdin_text=stdin_text, timeout_s=timeout_s
                )

            readiness_path = root / "readiness_check_v15a.py"
            self._write_readiness_stub(readiness_path)
            with mock.patch.object(driver, "_docker_exec_in_task", side_effect=_run_remapped):
                boot_info = driver.inject_container_helpers(
                    "ple-practice",
                    "task-c",
                    str(fake_ws),
                    readiness_path=readiness_path,
                    started_epoch=1700000000.0,
                    budget_sec=600.0,
                )
                self.assertTrue(boot_info["ok"])
                self.assertNotIn("boot_manifest_b64", boot_info)
                self.assertNotIn("initial_snapshot_b64", boot_info)
                host_backup = boot_info.pop("_host_backup")
                expected_keys = set(names)
                self.assertEqual(set(host_backup.keys()), expected_keys)
                self.assertEqual(victim.read_bytes(), b"caller data")
                self.assertEqual((fake_tmp / ".fm_tool_calls").read_bytes(), b"0\n")
                originals = {
                    k: (fake_tmp / Path(k).name).read_bytes() for k in expected_keys
                }

                # Simulate solver running rm -rf /tmp/* and overwriting one helper.
                for p in list(fake_tmp.iterdir()):
                    if p.is_dir():
                        shutil.rmtree(p)
                    else:
                        p.unlink()
                (fake_tmp / "workspace_manifest.py").write_bytes(b"corrupted")
                (fake_tmp / "argparse.py").write_text("raise RuntimeError('untrusted import')\n", encoding="utf-8")
                self._link_or_hardlink(fake_tmp / ".fm_boot_manifest.json", victim)

                with mock.patch.dict(os.environ, {"PYTHONPATH": str(fake_tmp)}):
                    readiness = driver.run_container_readiness(
                        "ple-practice", "task-c", str(fake_ws), 0, host_backup=host_backup,
                    )
                self.assertTrue(readiness["passed"])
                self.assertEqual(victim.read_bytes(), b"caller data")
                for k, orig_bytes in originals.items():
                    self.assertEqual((fake_tmp / Path(k).name).read_bytes(), orig_bytes)
                    self.assertFalse((fake_tmp / Path(k).name).is_symlink())

                previous = {name: (fake_tmp / name).stat() for name in names}
                manifest = driver.run_container_manifest(
                    "ple-practice", "task-c", str(fake_ws), host_backup=host_backup,
                )
                self.assertTrue(manifest["inventory_complete"])
                self.assertEqual(manifest["counts"]["inputs"], 1)
                for name in names:
                    self.assertTrue(os.path.samestat(previous[name], (fake_tmp / name).stat()))

    def test_episode_restores_helpers_and_cleans_snapshot_in_control_and_verify(self) -> None:
        for mode, scenario in (
            ("control", "normal"), ("verify", "normal"), ("verify", "cleanup_timeout"),
            ("verify", "foreign"), ("verify", "foreign_snapshot"), ("verify", "snapshot_timeout"),
            ("verify", "snapshot_bad_receipt"),
        ):
            cleanup_timeout = scenario == "cleanup_timeout"
            with self.subTest(mode=mode, scenario=scenario):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td).resolve()
                    ws = root / "ws"
                    fake_tmp = root / "tmp"
                    fake_tmp.mkdir()
                    snap_dir = root / "var" / "tmp" / ".fm_w16_snapshot"
                    (ws / "output").mkdir(parents=True)
                    (ws / "input.csv").write_text("k,v\na,1\n", encoding="utf-8")
                    delivered = ws / "output" / "deliverable.csv"
                    helper_dir = root / "helpers"
                    helper_dir.mkdir()
                    (helper_dir / "task_container_mcp_v5.py").write_text("# stub\n", encoding="utf-8")
                    self._write_readiness_stub(helper_dir / "readiness_check_v15a.py")
                    phases = []
                    boot_files = {}
                    cleanup_owner = None
                    caller = snap_dir.parent / "caller.txt"
                    caller.parent.mkdir(parents=True)
                    caller.write_bytes(b"keep")
                    if scenario.startswith("foreign"):
                        if scenario == "foreign_snapshot":
                            delivered.write_bytes(b"prior run")
                            wm.snapshot_outputs(ws, snap_dir)
                            delivered.unlink()
                        inside = snap_dir / "caller" / "keep.txt"
                        inside.parent.mkdir(parents=True)
                        inside.write_bytes(b"keep inside")

                    def corrupt():
                        for path in boot_files:
                            path.write_bytes(b"corrupted")

                    def on_turn(turn):
                        if turn == 1:
                            delivered.write_bytes(b"id,v\nA,1\n")
                        corrupt()

                    def run_local(_tb, _tc, _wd, cmd, *, stdin_text=None, timeout_s=30):
                        nonlocal cleanup_owner
                        phase = cmd[4] if len(cmd) > 4 else "boot"
                        phases.append(phase)
                        if phase == "cleanup" and cleanup_timeout:
                            cleanup_owner = json.loads(stdin_text)["owner"]
                            raise subprocess.TimeoutExpired(cmd, timeout_s)
                        proc = self._run_local_command(
                            cmd, fake_tmp, snap_dir, stdin_text=stdin_text, timeout_s=timeout_s
                        )
                        if proc.returncode == 0:
                            if phase in ("readiness", "manifest", "snapshot", "rollback"):
                                for path, content in boot_files.items():
                                    self.assertEqual(path.read_bytes(), content, str(path))
                            if phase == "boot":
                                boot_files.update(
                                    (p, p.read_bytes()) for p in fake_tmp.iterdir()
                                    if p.is_file() and p.name != ".fm_tool_calls"
                                )
                            elif phase == "manifest":
                                corrupt()
                            elif phase == "snapshot":
                                snap_file = snap_dir / "files" / "output" / delivered.name
                                self.assertEqual(snap_file.read_bytes(), b"id,v\nA,1\n")
                                self.assertEqual(snap_file.stat().st_mode & 0o222, 0)
                                if os.name != "nt":
                                    self.assertEqual(snap_dir.stat().st_mode & 0o222, 0)
                                if scenario == "snapshot_timeout":
                                    raise subprocess.TimeoutExpired(cmd, timeout_s)
                                if scenario == "snapshot_bad_receipt":
                                    proc.stdout = "{}"
                        return proc

                    with (
                        mock.patch.dict(os.environ, {"PLE_ACP_HELPER_DIR": str(helper_dir)}),
                        mock.patch.object(driver, "_docker_exec_in_task", side_effect=run_local),
                        mock.patch.object(driver, "find_copilot_exe", return_value=sys.executable),
                        mock.patch.object(driver, "get_personal_token", return_value="fake-token"),
                    ):
                        if scenario.startswith("foreign"):
                            with self.assertRaisesRegex(RuntimeError, "Container snapshot failed"):
                                self._run_episode_with_fake_client(
                                    ws, mode=mode, on_turn=on_turn, drop_on_turn2=False
                                )
                            self.assertEqual(inside.read_bytes(), b"keep inside")
                            self.assertEqual(phases, [
                                "boot", "readiness", "manifest", "snapshot", "cleanup"
                            ])
                            continue
                        if scenario.startswith("snapshot_"):
                            with self.assertRaises((subprocess.TimeoutExpired, ValueError)):
                                self._run_episode_with_fake_client(
                                    ws, mode=mode, on_turn=on_turn, drop_on_turn2=False
                                )
                            self.assertEqual(phases, ["boot", "readiness", "manifest", "snapshot", "cleanup"])
                            self.assertFalse(snap_dir.exists())
                            self.assertEqual(caller.read_bytes(), b"keep")
                            continue
                        receipt = self._run_episode_with_fake_client(
                            ws,
                            mode=mode,
                            on_turn=on_turn,
                            drop_on_turn2=mode == "verify",
                        )

                    self.assertNotIn("_host_backup", receipt["boot_info"])
                    expected = ["boot", "readiness", "manifest"]
                    if mode == "control":
                        self.assertEqual(receipt["interlude"]["snapshot_cleanup"], "not_needed")
                    else:
                        expected += ["snapshot", "readiness", "manifest", "rollback", "cleanup"]
                        self.assertTrue(receipt["post_turn2"]["rollback_applied"])
                        self.assertEqual(receipt["post_turn2"]["reason"], "all_outputs_missing")
                        self.assertEqual(receipt["interlude"]["snapshot_cleanup"],
                                         "failed" if cleanup_timeout else "removed")
                        self.assertEqual(delivered.read_bytes(), b"id,v\nA,1\n")
                        delivered.write_bytes(b"id,v\nA,2\n")
                    self.assertEqual(phases, expected)
                    self.assertEqual(snap_dir.exists(), cleanup_timeout)
                    self.assertEqual(caller.read_bytes(), b"keep")
                    if cleanup_timeout:
                        wm.cleanup_episode_snapshot(snap_dir, cleanup_owner)

    def _run_episode_with_fake_client(
        self,
        ws: Path,
        *,
        mode: str,
        on_turn,
        drop_on_turn2: bool,
    ) -> dict:
        model = "gemini-4-hydrogen"

        class _FakeClient:
            def __init__(self, cmd, *, cwd, env):
                self._cop_home = Path(env["COPILOT_HOME"])
                self.permission_requests: list = []
                self.stderr_lines: list[str] = []
                self._turn = 0
                self._closed = False

            def request(self, method, params, *, timeout_s=30.0):
                if method == "initialize":
                    return {"result": {"agentInfo": {"name": "fake", "version": "1.0.127"}}}
                if method == "session/new":
                    return {"result": {"sessionId": f"sess-{mode}"}}
                raise AssertionError(method)

            def send_prompt(self, session_id, prompt_text, *, timeout_s=30.0):
                ev_dir = self._cop_home / "session-state" / session_id
                ev_dir.mkdir(parents=True, exist_ok=True)
                ev_file = ev_dir / "events.jsonl"
                self._turn += 1
                on_turn(self._turn)
                if self._turn == 1:
                    lines = [
                        {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                        {
                            "type": "session.usage_record",
                            "data": {
                                "usage": {
                                    "model": model,
                                    "inputTokens": 1000,
                                    "outputTokens": 100,
                                    "cacheReadTokens": 800,
                                    "cacheWriteTokens": 0,
                                    "reasoningTokens": 10,
                                }
                            },
                        },
                        {"type": "assistant.turn_end", "data": {"turnId": "0"}},
                    ]
                    with ev_file.open("a", encoding="utf-8") as fh:
                        for row in lines:
                            fh.write(json.dumps(row) + "\n")
                    return (
                        {
                            "result": {
                                "stopReason": "end_turn",
                                "usage": {
                                    "inputTokens": 1000,
                                    "outputTokens": 100,
                                    "cachedReadTokens": 800,
                                    "cachedWriteTokens": 0,
                                    "thoughtTokens": 10,
                                },
                            }
                        },
                        "ok",
                        None,
                    )
                if drop_on_turn2:
                    (ws / "output" / "deliverable.csv").unlink()
                lines = [
                    {"type": "assistant.turn_start", "data": {"turnId": "1"}},
                    {
                        "type": "session.usage_record",
                        "data": {
                            "usage": {
                                "model": model,
                                "inputTokens": 1200,
                                "outputTokens": 50,
                                "cacheReadTokens": 1100,
                                "cacheWriteTokens": 0,
                                "reasoningTokens": 5,
                            }
                        },
                    },
                    {"type": "assistant.turn_end", "data": {"turnId": "1"}},
                ]
                with ev_file.open("a", encoding="utf-8") as fh:
                    for row in lines:
                        fh.write(json.dumps(row) + "\n")
                return (
                    {
                        "result": {
                            "stopReason": "end_turn",
                            "usage": {
                                "inputTokens": 2200,
                                "outputTokens": 150,
                                "cachedReadTokens": 1900,
                                "cachedWriteTokens": 0,
                                "thoughtTokens": 15,
                            },
                        }
                    },
                    "ok",
                    None,
                )

            def close(self):
                self._closed = True
                return 0

        with mock.patch.object(driver, "ACPClient", _FakeClient):
            return driver.run_acp_episode(
                mode=mode,
                task_container="task-c",
                workdir=str(ws),
                turn1_prompt="solve",
                model=model,
                wall_clock_cap_s=600.0,
            )

    def test_snapshot_protection_failure_does_not_leave_a_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "ws"
            snap_dir = root / "snap"
            (ws / "output").mkdir(parents=True)
            report = ws / "output" / "report.md"
            report.write_bytes(b"# Turn 1 Deliverable\n")
            chmod = Path.chmod

            def refuse_protection(path, mode):
                if path.name == "snapshot_meta.json" and not mode & 0o222:
                    raise PermissionError("test chmod failure")
                return chmod(path, mode)

            with mock.patch.object(Path, "chmod", refuse_protection):
                with self.assertRaisesRegex(PermissionError, "test chmod failure"):
                    wm.snapshot_episode_outputs(ws, snap_dir, owner="1" * 32)
            self.assertFalse(snap_dir.exists())
            self.assertEqual(set(root.iterdir()), {ws})
            self.assertEqual(report.read_bytes(), b"# Turn 1 Deliverable\n")

    def test_rollback_uses_content_not_snapshot_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws, snap_dir = root / "ws", root / "snap"
            report = ws / "output" / "report.md"
            report.parent.mkdir(parents=True)
            report.write_bytes(b"# Turn 1 Deliverable\n")

            meta = wm.snapshot_outputs(ws, snap_dir)
            snap_file = snap_dir / "files" / "output" / "report.md"
            if os.name != "nt":
                snap_file.chmod(0o777)
            report.write_bytes(b"corrupted by turn 2")
            rb = wm.rollback_outputs(ws, snap_dir, expected_snapshot=meta)
            self.assertTrue(rb["rollback_complete"])
            self.assertEqual(report.read_bytes(), b"# Turn 1 Deliverable\n")
            if os.name != "nt":
                self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            report.write_bytes(b"# Writable After Rollback\n")

    def test_cleanup_distinguishes_replaced_snapshot_from_absence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws, snap_dir, moved = root / "ws", root / "snap", root / "moved"
            ws.mkdir()
            owner = "1" * 32
            wm.snapshot_episode_outputs(ws, snap_dir, owner=owner)
            snap_dir.rename(moved)
            snap_dir.mkdir()
            victim = snap_dir / "caller.txt"
            victim.write_bytes(b"keep")

            with self.assertRaisesRegex(ValueError, "no longer owned"):
                wm.cleanup_episode_snapshot(snap_dir, owner)
            self.assertEqual(victim.read_bytes(), b"keep")
            victim.unlink()
            snap_dir.rmdir()
            self.assertFalse(wm.cleanup_episode_snapshot(snap_dir, owner))
            self.assertTrue(wm.cleanup_episode_snapshot(moved, owner))

    @unittest.skipUnless(sys.platform == "linux", "Container directory descriptors require Linux")
    def test_cleanup_deletes_from_owned_directory_if_public_name_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws, snap_dir, moved = root / "ws", root / "snap", root / "moved"
            report = ws / "output" / "report.md"
            report.parent.mkdir(parents=True)
            report.write_bytes(b"# Original deliverable\n")
            owner = "1" * 32
            wm.snapshot_episode_outputs(ws, snap_dir, owner=owner)
            victim = snap_dir / "files" / "caller.txt"
            rmtree = shutil.rmtree

            def replace_public_name(path, *args, **kwargs):
                if not moved.exists():
                    snap_dir.rename(moved)
                    victim.parent.mkdir(parents=True)
                    victim.write_bytes(b"keep")
                return rmtree(path, *args, **kwargs)

            with mock.patch.object(shutil, "rmtree", side_effect=replace_public_name):
                with self.assertRaisesRegex(ValueError, "no longer owned"):
                    wm.cleanup_episode_snapshot(snap_dir, owner)
            self.assertEqual(victim.read_bytes(), b"keep")
            self.assertFalse((moved / "files" / "output" / report.name).exists())
            self.assertTrue(wm.cleanup_episode_snapshot(moved, owner))

    def test_snapshot_publish_does_not_replace_an_existing_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws, snap_dir = root / "ws", root / "snap"
            ws.mkdir()
            publish = wm._publish_snapshot
            caller = None

            def create_competing_directory(stage, dest):
                nonlocal caller
                dest.mkdir()
                caller = dest.stat()
                publish(stage, dest)

            with mock.patch.object(wm, "_publish_snapshot", side_effect=create_competing_directory):
                with self.assertRaises(FileExistsError):
                    wm.snapshot_episode_outputs(ws, snap_dir, owner="1" * 32)
            self.assertTrue(os.path.samestat(caller, snap_dir.stat()))
            self.assertEqual(list(snap_dir.iterdir()), [])
            self.assertEqual(set(root.iterdir()), {ws, snap_dir})

    def test_custom_snapshot_cli_refresh_portable_rollback_and_required_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws, snap_dir = root / "ws", root / "custom"
            report = ws / "output" / "report.md"
            report.parent.mkdir(parents=True)
            report.write_bytes(b"# First version\n")
            command = [sys.executable, wm.__file__]
            args = ["--action", "snapshot", "--workspace", str(ws), "--snapshot-dir", str(snap_dir)]
            subprocess.run(command + args, check=True, capture_output=True)
            caller = snap_dir / "files" / "output" / "caller.txt"
            caller.write_bytes(b"keep")
            report.write_bytes(b"# Latest version\n")
            refreshed = subprocess.run(command + args, check=True, capture_output=True, text=True)
            self.assertEqual((caller.parent / report.name).read_bytes(), b"# Latest version\n")
            self.assertEqual(caller.read_bytes(), b"keep")
            for expected in ([], ["--expect-snapshot-stdin"]):
                with self.subTest(expected_receipt=bool(expected)):
                    report.write_bytes(b"# Turn 2 edit\n")
                    with (
                        mock.patch.object(wm, "_snapshot_directory", side_effect=FileNotFoundError("/proc/self/fd")),
                        mock.patch.object(sys, "stdin", io.StringIO(refreshed.stdout)),
                        redirect_stdout(io.StringIO()) as stdout,
                    ):
                        self.assertEqual(wm._cli([
                            "--action", "rollback", "--workspace", str(ws),
                            "--snapshot-dir", str(snap_dir), *expected,
                        ]), 0)
                    self.assertTrue(json.loads(stdout.getvalue())["rollback_complete"])
                    self.assertEqual(report.read_bytes(), b"# Latest version\n")
                    self.assertEqual(caller.read_bytes(), b"keep")
            for action in ("manifest", "snapshot", "rollback"):
                with self.subTest(action=action):
                    missing_workspace = subprocess.run(
                        command + ["--action", action], capture_output=True, text=True,
                    )
                    self.assertEqual(missing_workspace.returncode, 2)
                    self.assertIn("--workspace", missing_workspace.stderr)


class TestCancelledTurnChk2RouteVerification(unittest.TestCase):
    """Fail-closed CHK-2 route verification for cancelled mid-flight turns (Wave 18-C1)."""

    def test_cancelled_turn_with_valid_usage_frames_verifies_route_and_marks_incomplete(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {"turnId": "t0"}}
        end = {"type": "assistant.turn_end", "data": {"turnId": "t0"}}
        start_next = {"type": "assistant.turn_start", "data": {"turnId": "t1"}}
        usage_event = {
            "type": "assistant.usage",
            "data": _usage(turnId="t0", model=model, inputTokens=1200, outputTokens=80),
        }
        usage_record = {
            "type": "session.usage_record",
            "data": {
                "turnId": "t0",
                "usage": {
                    "model": model,
                    "inputTokens": 1200,
                    "outputTokens": 80,
                    "cacheReadTokens": 900,
                    "cacheWriteTokens": 0,
                    "reasoningTokens": 10,
                },
            },
        }
        usage_next = {
            "type": "assistant.usage",
            "data": _usage(turnId="t1", model=model, inputTokens=1400, outputTokens=90),
        }
        record_next = {
            "type": "session.usage_record",
            "data": {**usage_record["data"], "turnId": "t1"},
        }
        unframed_record = {"type": "session.usage_record", "data": {"usage": usage_record["data"]["usage"]}}
        cancel_resp = {"result": {"stopReason": "cancelled", "usage": _usage(inputTokens=1200, outputTokens=80)}}

        for label, events, resp in (
            ("assistant_usage_open_turn", [start, usage_event], cancel_resp),
            ("session_usage_record_open_turn", [start, usage_record], cancel_resp),
            ("valid_usage_with_legacy_metrics", [start, usage_event, {
                "type": "session.usage_record", "data": {"modelMetrics": {model: {}}},
            }], cancel_resp),
            ("session_usage_model_comes_from_nested_usage", [start, {
                "type": "session.usage_record",
                "data": {**usage_record["data"], "model": "other-model", "modelId": ""},
            }], cancel_resp),
            ("cancelled_without_acp_resp", [start, usage_event], None),
            ("closed_then_cancelled_open_turn", [start, usage_event, end, start_next, usage_next], cancel_resp),
            ("closed_then_cancelled_with_record", [start, usage_event, end, start_next, record_next], cancel_resp),
            ("unframed_before_open_turn", [unframed_record, start, usage_event], cancel_resp),
            ("unframed_between_frames", [start, usage_event, end, unframed_record, start_next, record_next], cancel_resp),
        ):
            for followup in (False, True):
                with self.subTest(label=label, followup=followup):
                    summary = driver._summarize_events_slice(
                        events,
                        resp,
                        followup=followup,
                        turn_status="cancelled",
                        requested_model=model,
                    )
                    self.assertTrue(summary["route_verified"])
                    self.assertEqual(summary["served_models"], [model])
                    self.assertFalse(summary["event_frames_complete"])

    def test_cancelled_idless_frame_requires_idless_evidence(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {}}
        usage = {"type": "assistant.usage", "data": _usage(model=model)}
        tagged_usage = {"type": "assistant.usage", "data": _usage(model=model, turnId="other")}
        tagged_end = {"type": "assistant.turn_end", "data": {"turnId": "other"}}
        late_end_resp = {"result": {"stopReason": "end_turn"}}

        for label, events, expected in (
            ("idless_assistant", [start, usage], True),
            ("idless_record", [start, {"type": "session.usage_record", "data": {"usage": usage["data"]}}], True),
            ("idless_end", [start, usage, {"type": "assistant.turn_end", "data": {}}], True),
            ("unbound_assistant", [start, tagged_usage], False),
            ("unbound_end", [start, usage, tagged_end], False),
            ("unbound_record_envelope", [start, usage, {
                "type": "session.usage_record", "data": {"turnId": "other", "usage": usage["data"]},
            }], False),
            ("unbound_record_payload", [start, usage, {
                "type": "session.usage_record", "data": {"usage": tagged_usage["data"]},
            }], False),
        ):
            with self.subTest(label=label):
                summary = driver._summarize_events_slice(
                    events, late_end_resp, turn_status="cancelled", requested_model=model,
                )
                self.assertEqual(summary["route_verified"], expected)
                self.assertEqual(summary["served_models"], [model] if expected else [])

        completed = driver._summarize_events_slice(
            [start, tagged_usage, tagged_end], late_end_resp, turn_status="ok", requested_model=model,
        )
        self.assertTrue(completed["route_verified"])

    def test_cancelled_turn_completing_during_cancel_grace_uses_only_its_own_frame(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {"turnId": "t0"}}
        end = {"type": "assistant.turn_end", "data": {"turnId": "t0"}}
        start_next = {"type": "assistant.turn_start", "data": {"turnId": "t1"}}
        end_next = {"type": "assistant.turn_end", "data": {"turnId": "t1"}}
        usage_event = {"type": "assistant.usage", "data": _usage(turnId="t0", model=model)}
        unframed_record = {"type": "session.usage_record", "data": {"usage": _usage(model=model)}}
        late_end_resp = {"result": {"stopReason": "end_turn"}}

        cases = [
            ("late_end_turn_with_usage", [start, usage_event, end], True),
            ("unframed_after_closed_turn", [start, usage_event, end, unframed_record], True),
            ("late_end_turn_without_usage", [start, end], False),
            ("unframed_before_turn_with_no_usage", [unframed_record, start, end], False),
            ("late_end_turn_borrowing_earlier_frame", [start, usage_event, end, start_next, end_next], False),
            ("missing_start_envelope", [{"type": "assistant.turn_start"}, usage_event, end], False),
            ("missing_usage_envelope", [start, usage_event, {"type": "assistant.usage"}, end], False),
            ("missing_end_envelope", [start, usage_event, {"type": "assistant.turn_end"}], False),
        ]
        for label, data in (("empty", {}), ("id_only", {"turnId": "t0"})):
            record = {"type": "session.usage_record", "data": data}
            cases.append((f"{label}_record_after_closed_turn", [start, usage_event, end, record], False))
        named_start = {"type": "assistant.turn_start", "data": {"turnId": "t0", "model": model}}
        for label, event in (
            ("assistant", usage_event),
            ("record_envelope", {
                "type": "session.usage_record", "data": {"turnId": "t0", "usage": _usage(model=model)},
            }),
            ("record_nested", {
                "type": "session.usage_record", "data": {"usage": _usage(turnId="t0", model=model)},
            }),
        ):
            cases.extend((
                (f"{label}_after_closed_turn", [start, usage_event, end, event], True),
                (f"{label}_is_not_in_frame_proof", [named_start, end, event], False),
            ))
        for label, event in (
            ("assistant", {"type": "assistant.usage", "data": _usage(turnId="other", model=model)}),
            ("record_envelope", {
                "type": "session.usage_record", "data": {"turnId": "other", "usage": usage_event["data"]},
            }),
            ("record_nested", {
                "type": "session.usage_record", "data": {"turnId": "t0", "usage": _usage(turnId="other", model=model)},
            }),
        ):
            cases.append((f"{label}_conflicts_with_closed_turn", [start, usage_event, end, event], False))

        for label, events, expected in cases:
            for followup in (False, True):
                with self.subTest(label=label, followup=followup):
                    summary = driver._summarize_events_slice(
                        events, late_end_resp, followup=followup, turn_status="cancelled", requested_model=model,
                    )
                    self.assertEqual(summary["route_verified"], expected)
                    self.assertEqual(summary["served_models"], [model] if expected else [])

    def test_untagged_record_counts_for_accounting_but_cannot_prove_cancelled_followup(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {"turnId": "t2"}}
        end = {"type": "assistant.turn_end", "data": {"turnId": "t2"}}
        record = {"type": "session.usage_record", "data": {"usage": _usage(model=model, inputTokens=500)}}
        own_usage = {"type": "assistant.usage", "data": _usage(model=model, turnId="t2")}
        end_resp = {"result": {"stopReason": "end_turn"}}

        for label, events, response, followup, status, expected, usage_count in (
            ("first_turn", [start, record], None, False, "cancelled", True, 1),
            ("open_followup", [start, record], None, True, "cancelled", False, 1),
            ("closed_in_grace", [start, record, end], end_resp, True, "cancelled", False, 1),
            ("independent_proof", [start, own_usage, record], None, True, "cancelled", True, 2),
            ("closed_with_untagged_record", [start, own_usage, record, end], end_resp, True, "cancelled", False, 2),
            ("tail_after_untagged_record", [
                start, own_usage, record, end, {"type": "assistant.turn_start", "data": {"turnId": "t3"}},
            ], {"result": {"stopReason": "cancelled"}}, True, "cancelled", False, 2),
            ("completed_followup", [start, record, end], end_resp, True, "ok", True, 1),
        ):
            with self.subTest(label=label):
                summary = driver._summarize_events_slice(
                    events, response, followup=followup, turn_status=status, requested_model=model,
                )
                self.assertEqual(summary["route_verified"], expected)
                self.assertEqual(summary["served_models"], [model] if expected else [])
                self.assertEqual(summary["usage_event_count"], usage_count)
                self.assertEqual(summary["per_call_usage"][-1]["input_tokens"], 500)

    def test_cancelled_terminal_shape_checks_models_and_ids_across_the_slice(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {"turnId": "13"}}
        usage = {"type": "assistant.usage", "data": _usage(model=model, turnId="13")}
        end = {"type": "assistant.turn_end", "data": {"turnId": "13"}}
        resp = {"result": {"stopReason": "cancelled"}}
        for tail in ([], [{"type": "assistant.turn_start", "data": {"turnId": "14"}}]):
            expected_id = "14" if tail else "13"
            cases = [
                ("clean", [], [], True),
                ("foreign_selected_model", [{"type": "session.start", "data": {"selectedModel": "other"}}], [], False),
                ("foreign_tool_baseline", [{"type": "session.tool_baseline", "data": {"model": "other"}}], [], False),
                ("malformed_tool_baseline", [{"type": "session.tool_baseline", "data": {"model": None}}], [], False),
                ("malformed_metrics", [], [
                    {"type": "session.usage_record", "data": {"modelMetrics": {model: None}}},
                ], False),
                ("metrics_event_with_matching_id", [], [
                    {"type": "session.usage_record", "data": {"turnId": expected_id, "modelMetrics": {model: {}}}},
                ], not tail),
            ]
            for record in (
                {"turnId": "wrong", "data": {"modelMetrics": {model: {}}}},
                {"data": {"turnId": "wrong", "modelMetrics": {model: {}}}},
                {"data": {"modelMetrics": {model: {}}, "usage": _usage(model=model, turnId="wrong")}},
            ):
                cases.append(("conflicting_metrics_id", [], [{"type": "session.usage_record", **record}], False))
            for label, prefix, suffix, expected in cases:
                for followup in (False, True):
                    with self.subTest(label=label, tail=bool(tail), followup=followup, suffix=suffix):
                        summary = driver._summarize_events_slice(
                            [*prefix, start, usage, end, *tail, *suffix], resp, followup=followup,
                            turn_status="cancelled", requested_model=model,
                        )
                        self.assertEqual(summary["served_models"], [model] if expected else [])

    def test_cancelled_frame_route_does_not_require_complete_accounting(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {"turnId": "0"}}
        end = {"type": "assistant.turn_end", "data": {"turnId": "0"}}
        next_start = {"type": "assistant.turn_start", "data": {"turnId": "1"}}
        next_usage = {"type": "assistant.usage", "data": _usage(model=model, turnId="1")}
        partial = {"model": model, "turnId": "0", "inputTokens": 100, "outputTokens": 20}
        cancel_resp = {"result": {"stopReason": "cancelled"}}

        for usage_event in (
            {"type": "assistant.usage", "data": partial},
            {"type": "session.usage_record", "data": {"usage": partial}},
        ):
            for shape, tail, response, complete_calls in (
                ("open_with_usage", [next_start, next_usage], None, 1),
                ("closed", [], cancel_resp, 0),
                ("empty_tail", [next_start], cancel_resp, 0),
            ):
                for followup in (False, True):
                    with self.subTest(kind=usage_event["type"], shape=shape, followup=followup):
                        summary = driver._summarize_events_slice(
                            [start, usage_event, end, *tail], response,
                            followup=followup, turn_status="cancelled", requested_model=model,
                        )
                        self.assertEqual(summary["served_models"], [model])
                        self.assertTrue(summary["route_verified"])
                        self.assertFalse(summary["event_frames_complete"])
                        self.assertEqual(summary["usage_event_count"], complete_calls)

    def test_cancelled_followup_allows_idless_empty_tail_after_user_boundary(self) -> None:
        model = "gemini-4-neon"
        turn1 = [
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {"type": "assistant.usage", "data": _usage(model=model, turnId="0")},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
        ]
        followup = [
            {"type": "user.message", "data": {}},
            *turn1,
            {"type": "assistant.turn_start", "data": {}},
        ]
        turn1_resp = {"result": {"stopReason": "end_turn"}}
        turn1_summary = driver._summarize_events_slice(turn1, turn1_resp, requested_model=model)
        _, summary, _, _ = driver._summarize_followup(
            turn1_summary, turn1, followup, followup, turn1_resp, {"result": {"stopReason": "cancelled"}},
            turn2_status="cancelled", model=model, shutdown_confirmed=True,
        )
        self.assertEqual(summary["served_models"], [model])
        self.assertEqual(summary["usage_event_count"], 1)

    def test_cancelled_turn_with_zero_usage_frames_fails_closed(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {"turnId": "t0"}}
        named_start = {"type": "assistant.turn_start", "data": {"turnId": "t0", "model": model}}
        named_end = {"type": "assistant.turn_end", "data": {"turnId": "t0", "model": model}}
        start_next = {"type": "assistant.turn_start", "data": {"turnId": "t1", "model": model}}
        usage = _usage(turnId="t0", model=model, inputTokens=500, outputTokens=20)
        event = {"type": "assistant.usage", "data": usage}
        record = {"type": "session.usage_record", "data": {"usage": usage}}
        metrics_only = {"type": "session.usage_record", "data": {"modelMetrics": {model: {}}}}
        cancel_resp = {"result": {"stopReason": "cancelled"}}

        for label, events in (
            ("empty_events", []),
            ("unframed_usage_only", [{"type": "session.usage_record", "data": {"usage": _usage(model=model)}}]),
            ("open_turn_no_usage", [start]),
            ("named_start_no_usage", [named_start]),
            ("model_metrics_only_no_usage", [start, metrics_only]),
            ("named_start_and_metrics_no_usage", [named_start, metrics_only]),
            ("closed_frame_no_usage", [start, named_end]),
        ):
            for followup in (False, True):
                with self.subTest(label=label, followup=followup):
                    summary = driver._summarize_events_slice(
                        events,
                        cancel_resp,
                        followup=followup,
                        turn_status="cancelled",
                        requested_model=model,
                    )
                    self.assertFalse(summary["route_verified"])
                    self.assertEqual(summary["served_models"], [])

        # Completed verified frame(s) followed by cancelled close or zero-usage open tail
        # verify ONLY with explicit valid stopReason and fail closed on missing/other stopReason.
        for label, events, allowed_stops, blocked_stops in (
            (
                "closed_usage_before_open_frame",
                [start, event, named_end, start_next],
                (cancel_resp,),
                (None, {"result": {}}, {"result": {"stopReason": "end_turn"}}, {"result": {"stopReason": "max_tokens"}}),
            ),
            (
                "closed_record_before_open_frame",
                [start, record, named_end, start_next],
                (cancel_resp,),
                (None, {"result": {}}, {"result": {"stopReason": "end_turn"}}, {"result": {"stopReason": "max_tokens"}}),
            ),
            (
                "closed_usage_without_open_frame",
                [start, event, named_end],
                (cancel_resp, {"result": {"stopReason": "end_turn"}}),
                (None, {"result": {}}, {"result": {"stopReason": "max_tokens"}}),
            ),
        ):
            for followup in (False, True):
                for resp in allowed_stops:
                    with self.subTest(label=label, followup=followup, resp=resp, expected=True):
                        summary = driver._summarize_events_slice(
                            events,
                            resp,
                            followup=followup,
                            turn_status="cancelled",
                            requested_model=model,
                        )
                        self.assertTrue(summary["route_verified"])
                        self.assertEqual(summary["served_models"], [model])
                for resp in blocked_stops:
                    with self.subTest(label=label, followup=followup, resp=resp, expected=False):
                        summary = driver._summarize_events_slice(
                            events,
                            resp,
                            followup=followup,
                            turn_status="cancelled",
                            requested_model=model,
                        )
                        self.assertFalse(summary["route_verified"])
                        self.assertEqual(summary["served_models"], [])

    def test_cancelled_turn_with_mixed_foreign_or_malformed_models_fails_closed(self) -> None:
        model = "gemini-4-neon"
        start = {"type": "assistant.turn_start", "data": {"turnId": "t0"}}
        valid_usage = {
            "type": "assistant.usage",
            "data": _usage(turnId="t0", model=model, inputTokens=500, outputTokens=20),
        }
        foreign_usage = {
            "type": "assistant.usage",
            "data": _usage(turnId="t0", model="other-model", inputTokens=500, outputTokens=20),
        }
        unattributed_usage = {
            "type": "assistant.usage",
            "data": {"turnId": "t0", "inputTokens": 500, "outputTokens": 20},
        }
        stray_turn_usage = {
            "type": "assistant.usage",
            "data": _usage(turnId="other-turn", model=model, inputTokens=500, outputTokens=20),
        }
        foreign_record_usage = {
            "type": "session.usage_record",
            "data": {"turnId": "t0", "usage": _usage(model="other-model", inputTokens=500, outputTokens=20)},
        }
        foreign_metrics = {
            "type": "session.usage_record",
            "data": {"modelMetrics": {model: {}, "other-model": {}}},
        }
        cancel_resp = {"result": {"stopReason": "cancelled"}}

        cases: list[tuple[str, list[dict], str | None]] = [
            ("foreign_model", [start, foreign_usage], model),
            ("mixed_models", [start, valid_usage, foreign_usage], model),
            ("foreign_session_usage_record", [start, foreign_record_usage], model),
            ("valid_usage_plus_foreign_metrics", [start, valid_usage, foreign_metrics], model),
            ("missing_record_envelope", [start, valid_usage, {"type": "session.usage_record"}], model),
            ("missing_model_on_second_usage", [start, valid_usage, unattributed_usage], model),
            ("stray_turn_id_usage", [start, valid_usage, stray_turn_usage], model),
            ("valid_model_with_blank_model_id", [start, {
                "type": "assistant.usage",
                "data": _usage(turnId="t0", model=model, modelId="", inputTokens=500, outputTokens=20),
            }], model),
            ("blank_requested_model", [start, valid_usage], ""),
            ("whitespace_requested_model", [start, valid_usage], "   "),
            ("none_requested_model", [start, valid_usage], None),
        ]
        for bad_label, bad_value in (("null", None), ("list", []), ("string", "usage")):
            for field, data in (
                ("data", bad_value),
                ("usage", {"turnId": "t0", "usage": bad_value}),
                ("modelMetrics", {"modelMetrics": bad_value}),
            ):
                bad_record = {"type": "session.usage_record", "data": data}
                cases.append((
                    f"valid_plus_malformed_record_{field}_{bad_label}", [start, valid_usage, bad_record], model,
                ))
        for label, data in (("empty", {}), ("id_only", {"turnId": "t0"})):
            record = {"type": "session.usage_record", "data": data}
            cases.extend((
                (f"{label}_record_before_frame", [record, start, valid_usage], model),
                (f"{label}_record_in_frame", [start, valid_usage, record], model),
            ))
        for label, data in (
            ("foreign", {"usage": _usage(model="other-model")}),
            ("missing_model", {"usage": _usage()}),
            ("blank_model", {"usage": _usage(model="")}),
            ("envelope_turn_id", {"turnId": "other-turn", "usage": _usage(model=model)}),
            ("nested_turn_id", {"usage": _usage(turnId="other-turn", model=model)}),
        ):
            record = {"type": "session.usage_record", "data": data}
            cases.append((f"unframed_{label}_before_valid_frame", [record, start, valid_usage], model))
        for bad_label, bad_model in (
            ("empty_string", ""),
            ("whitespace_only", "   "),
            ("padded_whitespace", f" {model} "),
            ("none_value", None),
            ("non_string_int", 123),
        ):
            bad_usage = {
                "type": "assistant.usage",
                "data": {
                    "turnId": "t0",
                    "model": bad_model,
                    "inputTokens": 500,
                    "outputTokens": 20,
                    "cacheReadTokens": 0,
                    "cacheWriteTokens": 0,
                    "reasoningTokens": 0,
                },
            }
            cases.append((f"malformed_only_{bad_label}", [start, bad_usage], model))
            cases.append((f"valid_plus_malformed_{bad_label}", [start, valid_usage, bad_usage], model))

        for label, events, req_model in cases:
            for followup in (False, True):
                with self.subTest(label=label, followup=followup):
                    summary = driver._summarize_events_slice(
                        events,
                        cancel_resp,
                        followup=followup,
                        turn_status="cancelled",
                        requested_model=req_model,
                    )
                    self.assertFalse(summary["route_verified"])
                    self.assertEqual(summary["served_models"], [])

    def test_normal_completed_turn_preserves_route_verification_and_marks_complete(self) -> None:
        model = "gemini-4-neon"
        events = [
            {"type": "assistant.turn_start", "data": {"turnId": "t0", "modelId": ""}},
            {"type": "assistant.usage", "data": _usage(
                turnId="t0", model=model, modelId="", inputTokens=500, outputTokens=40,
            )},
            {"type": "session.usage_record", "data": {
                "model": "ignored-envelope-model",
                "modelMetrics": {"": {}, model: {}},
                "usage": {
                    "model": model, "modelId": None, "inputTokens": 1, "outputTokens": 1,
                    "cacheReadTokens": 0, "cacheWriteTokens": 0, "reasoningTokens": 0,
                },
            }},
            {"type": "session.usage_record", "data": {"turnId": "t0"}},
            {"type": "assistant.turn_end", "data": {"turnId": "t0", "modelId": None}},
        ]
        ok_resp = {"result": {"stopReason": "end_turn", "usage": _usage(inputTokens=500, outputTokens=40)}}
        cancel_resp = {"result": {"stopReason": "cancelled"}}

        for status, response in (("ok", ok_resp), (None, cancel_resp)):
            with self.subTest(status=status):
                summary = driver._summarize_events_slice(
                    events,
                    response,
                    turn_status=status,
                    requested_model=model,
                )
                self.assertTrue(summary["route_verified"])
                self.assertEqual(summary["served_models"], [model])
                self.assertTrue(summary["event_frames_complete"])

        open_summary = driver._summarize_events_slice(
            events[:-1],
            ok_resp,
            turn_status="ok",
            requested_model=model,
        )
        self.assertFalse(open_summary["route_verified"])
        self.assertEqual(open_summary["served_models"], [])
        self.assertFalse(open_summary["event_frames_complete"])

    def test_completed_route_preserves_foreign_models_without_verifying(self) -> None:
        foreign = "other-model"
        events = _framed_events({"type": "assistant.usage", "data": _usage(model=foreign)})
        summary = driver._summarize_events_slice(
            events, {"result": {"stopReason": "end_turn"}},
            turn_status="ok", requested_model="gemini-4-neon",
        )
        self.assertEqual(summary["served_models"], [foreign])
        self.assertFalse(summary["route_verified"])

    def test_cli_cancelled_and_completed_turn_receipts_and_exit_codes(self) -> None:
        model = "gemini-4-neon"
        script = textwrap.dedent("""\
            import json
            import os
            import pathlib
            import sys

            MODE = sys.argv[1]
            MODEL = sys.argv[2]
            SESSION_ID = "fake-cancel-session"
            EVENTS = pathlib.Path(os.environ["COPILOT_HOME"]) / "session-state" / SESSION_ID / "events.jsonl"
            USAGE = {
                "inputTokens": 1000,
                "outputTokens": 50,
                "cacheReadTokens": 800,
                "cacheWriteTokens": 0,
                "reasoningTokens": 10,
                "totalTokens": 1050,
            }
            pending_prompt_id = None
            turn = 0

            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    print(json.dumps({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {"agentInfo": {"name": "FakeCopilot", "version": "1.0.128"}},
                    }), flush=True)
                elif method == "session/new":
                    print(json.dumps({
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {"sessionId": SESSION_ID},
                    }), flush=True)
                elif method == "session/prompt":
                    turn += 1
                    reused_id = MODE.startswith("followup_reused_")
                    idless_start = MODE == "cancel_idless_tagged_closed"
                    turn_id = "1" if reused_id else str(turn)
                    completed = MODE in ("complete_ok", "followup_ok") or (MODE.startswith("followup_") and turn == 1)
                    legacy_only = MODE == "followup_legacy_only" and turn == 2
                    start_data = {} if idless_start else {"turnId": turn_id}
                    if legacy_only:
                        start_data["model"] = MODEL
                    repaired_tail = MODE.startswith("followup_repaired_")
                    EVENTS.parent.mkdir(parents=True, exist_ok=True)
                    with EVENTS.open("a", encoding="utf-8") as fh:
                        opening_rows = []
                        if MODE == "followup_ok" and turn == 2:
                            fh.write(',"data":{}}\\n')
                        elif repaired_tail and turn == 2:
                            tail_model = "other-model" if MODE.startswith("followup_repaired_foreign_") else MODEL
                            tail_usage = {"model": tail_model, **USAGE}
                            if MODE == "followup_repaired_conflicting_closed":
                                tail_usage["turnId"] = "2"
                            fh.write(',"data":' + json.dumps({
                                "turnId": "1",
                                "usage": tail_usage,
                            }) + '}\\n')
                        elif MODE.startswith(("followup_late_", "followup_reused_")) and turn == 2:
                            late_model = "other-model" if MODE.endswith("_foreign_closed") else MODEL
                            nested_id = "2" if MODE == "followup_late_conflicting_closed" else "1"
                            opening_rows = [
                                ("assistant.usage", {"turnId": "1", "model": MODEL, **USAGE}),
                                ("session.usage_record", {"turnId": "1", "usage": {"model": MODEL, **USAGE}}),
                                ("session.usage_record", {"usage": {"turnId": "1", "model": late_model, **USAGE}}),
                                ("session.usage_record", {
                                    "turnId": "1", "usage": {"turnId": nested_id, "model": MODEL, **USAGE},
                                }),
                            ]
                            if MODE == "followup_late_null_usage_closed":
                                opening_rows.append(("session.usage_record", {"turnId": "1", "usage": None}))
                            if reused_id:
                                variant = MODE.removeprefix("followup_reused_").removesuffix("_closed")
                                index = ("assistant", "envelope", "nested", "both").index(variant)
                                opening_rows = [opening_rows[index]]
                        start_row = ("assistant.turn_start", start_data)
                        if reused_id or MODE.startswith("followup_late_after_start_"):
                            opening_rows.insert(0, start_row)
                        else:
                            opening_rows.append(start_row)
                        for event_type, data in opening_rows:
                            fh.write(json.dumps({"type": event_type, "data": data}) + "\\n")
                        if MODE in ("cancel_unicode", "followup_unicode"):
                            fh.write(json.dumps({
                                "type": "assistant.message", "data": {"content": "first\\u2028second"},
                            }, ensure_ascii=False) + "\\n")
                        if MODE != "cancel_zero_usage" and not legacy_only and not (reused_id and turn == 2):
                            fh.write(json.dumps({
                                "type": "assistant.usage",
                                "data": {"turnId": turn_id, "model": MODEL, **USAGE},
                            }) + "\\n")
                        if (MODE.endswith("_unconfirmed_shutdown") and not completed) or (
                            MODE == "followup_final_read_error" and turn == 1
                        ):
                            fh.write(json.dumps({
                                "type": "tool.execution_start",
                                "data": {"arguments": {"command": "python example.py"}},
                            }) + "\\n")
                        if completed:
                            fh.write(json.dumps({"type": "assistant.turn_end", "data": {"turnId": turn_id}}) + "\\n")
                        if (MODE == "followup_ok" or repaired_tail) and turn == 1:
                            fh.write('{"type":"session.usage_record"')
                        elif MODE == "followup_repaired_malformed":
                            fh.write("{\\n")
                        elif MODE == "followup_open" and turn == 1:
                            fh.write("null\\n")
                        elif MODE in ("complete_ok", "cancel_malformed", "followup_malformed") and (
                            MODE != "followup_malformed" or turn == 2
                        ):
                            fh.write('{"type":"session.usage_record","data":{"usage":{"model":"other-model"')
                    if completed or MODE == "cancel_without_timeout":
                        print(json.dumps({
                            "jsonrpc": "2.0",
                            "id": mid,
                            "result": {
                                "stopReason": "end_turn" if completed else "cancelled",
                                "usage": USAGE,
                            },
                        }), flush=True)
                    else:
                        pending_prompt_id = mid
                elif method == "session/cancel" and pending_prompt_id is not None:
                    if MODE.endswith(("_closed", "_delayed_close")) or MODE in (
                        "followup_legacy_only", "followup_repaired_malformed",
                    ):
                        with EVENTS.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps({"type": "assistant.turn_end", "data": {"turnId": turn_id}}) + "\\n")
                    print(json.dumps({
                        "jsonrpc": "2.0",
                        "id": pending_prompt_id,
                        "result": {
                            "stopReason": "end_turn" if MODE.startswith("followup_") or idless_start else "cancelled",
                            "usage": {"totalTokens": 1050} if idless_start else USAGE,
                        },
                    }), flush=True)
                    pending_prompt_id = None
        """)
        orig_acp_client = driver.ACPClient
        orig_send_prompt = orig_acp_client.send_prompt
        orig_close = orig_acp_client.close
        read_events = driver._read_session_events

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            server = root / "fake_cancel_acp.py"
            server.write_text(script, encoding="utf-8")
            ws = root / "ws"
            ws.mkdir()
            prompt = root / "prompt.txt"
            prompt.write_text("synthetic", encoding="utf-8")
            receipt_path = root / "receipt.json"
            outputs = [{"relpath": "output/test.csv", "size_bytes": 100}]
            manifest = {
                "elapsed_ms": 1.0, "budget_exceeded": False, "inventory_complete": True,
                "counts": {"outputs": 1}, "outputs": outputs, "structured_inputs": ["inputs/test.csv"],
            }

            for scenario, turn1_status, turn2_status, expected_reason, expected_chk2, expected_exit in (
                ("cancel_with_usage", "cancelled", "skipped", "solver_timeout", True, 1),
                ("cancel_idless_tagged_closed", "cancelled", "skipped", "solver_timeout", False, 1),
                ("cancel_unconfirmed_shutdown", "cancelled", "skipped", "solver_timeout", False, 1),
                ("cancel_unicode", "cancelled", "skipped", "solver_timeout", True, 1),
                ("cancel_malformed", "cancelled", "skipped", "solver_timeout", False, 1),
                ("cancel_zero_usage", "cancelled", "skipped", "solver_timeout", False, 1),
                ("cancel_without_timeout", "cancelled", "skipped", None, True, 1),
                ("complete_ok", "ok", "skipped", None, True, 0),
                ("followup_ok", "ok", "ok", None, True, 0),
                ("followup_open", "ok", "cancelled", "solver_timeout", True, 1),
                ("followup_unconfirmed_shutdown", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_delayed_close", "ok", "cancelled", "solver_timeout", True, 1),
                ("followup_final_read_error", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_malformed", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_closed", "ok", "cancelled", "solver_timeout", True, 0),
                ("followup_legacy_only", "ok", "cancelled", "solver_timeout", False, 0),
                ("followup_unicode", "ok", "cancelled", "solver_timeout", True, 1),
                ("followup_repaired_open", "ok", "cancelled", "solver_timeout", True, 1),
                ("followup_repaired_closed", "ok", "cancelled", "solver_timeout", True, 0),
                ("followup_repaired_malformed", "ok", "cancelled", "solver_timeout", False, 0),
                ("followup_repaired_foreign_open", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_repaired_foreign_closed", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_repaired_foreign_delayed_close", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_late_open", "ok", "cancelled", "solver_timeout", True, 1),
                ("followup_late_closed", "ok", "cancelled", "solver_timeout", True, 0),
                ("followup_late_foreign_closed", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_late_after_start_closed", "ok", "cancelled", "solver_timeout", True, 0),
                ("followup_late_after_start_foreign_closed", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_reused_assistant_closed", "ok", "cancelled", "solver_timeout", False, 0),
                ("followup_reused_envelope_closed", "ok", "cancelled", "solver_timeout", False, 0),
                ("followup_reused_nested_closed", "ok", "cancelled", "solver_timeout", False, 0),
                ("followup_reused_both_closed", "ok", "cancelled", "solver_timeout", False, 0),
                ("followup_late_conflicting_closed", "ok", "cancelled", "solver_timeout", False, 1),
                ("followup_late_null_usage_closed", "ok", "cancelled", "solver_timeout", False, 0),
                ("followup_repaired_conflicting_closed", "ok", "cancelled", "solver_timeout", False, 1),
            ):
                with self.subTest(scenario=scenario):
                    def _fake_client_factory(_cmd, *, cwd, env, _scenario=scenario):
                        return orig_acp_client(
                            [sys.executable, str(server), _scenario, model],
                            cwd=cwd,
                            env=env,
                        )

                    def send_prompt(self_client, session_id, text, *, timeout_s):
                        if turn1_status == "cancelled" and expected_reason == "solver_timeout":
                            timeout_s = min(timeout_s, 0.25)
                        return orig_send_prompt(self_client, session_id, text, timeout_s=timeout_s)

                    shutdown_unconfirmed = scenario.endswith("_unconfirmed_shutdown")
                    final_read_error = scenario == "followup_final_read_error"
                    delayed_close = scenario.endswith("_delayed_close") or final_read_error
                    close_calls = 0
                    archive_path = "/work/w20/exports/t2_delayed.tar.gz"
                    archive_receipt = {
                        "ok": True, "toolbox_path": archive_path, "sha256": "a" * 64,
                        "bytes": 123, "error": None,
                    }

                    def close(self_client):
                        nonlocal close_calls
                        close_calls += 1
                        rc = orig_close(self_client)
                        return None if shutdown_unconfirmed or (delayed_close and close_calls == 1) else rc

                    def read_session_events(copilot_home, session_id):
                        if final_read_error and close_calls == 2:
                            raise OSError("synthetic event log read failure after shutdown")
                        return read_events(copilot_home, session_id)

                    followup = turn2_status != "skipped"
                    with (
                        mock.patch.object(driver, "find_copilot_exe", return_value=sys.executable),
                        mock.patch.object(driver, "get_personal_token", return_value="fake-token"),
                        mock.patch.object(driver, "_resolve_helper_file", return_value=server),
                        mock.patch.object(
                            driver,
                            "inject_container_helpers",
                            return_value={"ok": True, "_host_backup": dict.fromkeys(driver._BACKUP_NAMES, "")},
                        ),
                        mock.patch.object(driver, "run_container_readiness", return_value={"passed": True, "telemetry": {"check_wall_ms": 1.0}}),
                        mock.patch.object(driver, "run_container_manifest", return_value=manifest),
                        mock.patch.object(driver, "run_container_snapshot", return_value={"snapshotted_outputs": outputs}),
                        mock.patch.object(driver, "_identify_t1_export_workspace", return_value=[1, 2]),
                        mock.patch.object(driver, "export_turn1_workspace_archive", return_value=archive_receipt) as export,
                        mock.patch.object(driver, "run_container_rollback", return_value={
                            "rollback_complete": True, "restored_files": [], "deleted_new_files": [], "failures": [],
                        }) as rollback,
                        mock.patch.object(driver, "cleanup_container_snapshot", return_value=True),
                        mock.patch.object(driver, "ACPClient", side_effect=_fake_client_factory),
                        mock.patch.object(orig_acp_client, "send_prompt", new=send_prompt),
                        mock.patch.object(orig_acp_client, "close", new=close),
                        mock.patch.object(driver, "_read_session_events", side_effect=read_session_events),
                        redirect_stdout(io.StringIO()) as stdout,
                    ):
                        argv = [
                            "--task-container", "offline", "--workdir", str(ws), "--prompt-file", str(prompt),
                            "--out-receipt", str(receipt_path), "--model", model,
                            "--mode", "verify" if followup else "control",
                        ]
                        if turn2_status == "cancelled":
                            argv.extend(["--sub-deadline-cap-s", "1"])
                        if scenario == "followup_repaired_conflicting_closed":
                            argv.extend(["--usage-accounting-mode", "per_turn"])
                        if scenario == "followup_delayed_close":
                            argv.extend(["--export-t2-candidate-archive", archive_path])
                        operations = mock.Mock()
                        operations.attach_mock(export, "export")
                        operations.attach_mock(rollback, "rollback")
                        export.side_effect = lambda *_args, **_kwargs: (
                            archive_receipt if close_calls == 2 else self.fail("archive before confirmed shutdown")
                        )
                        exit_code = driver.main(argv)

                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    cli = json.loads(stdout.getvalue())
                    self.assertEqual(exit_code, expected_exit)
                    self.assertNotIn("turn_incomplete", receipt)
                    self.assertNotIn("cancel_reason", receipt)
                    for turn, status in (("turn1", turn1_status), ("turn2", turn2_status)):
                        self.assertEqual(receipt[turn]["status"], status)
                        self.assertEqual(receipt[turn]["turn_incomplete"], status == "cancelled")
                        self.assertEqual(receipt[turn]["cancel_reason"], expected_reason if status == "cancelled" else None)
                    self.assertEqual(cli["turn_incomplete"], "cancelled" in (turn1_status, turn2_status))
                    self.assertEqual(cli["cancel_reason"], expected_reason)
                    self.assertEqual(cli["served_model_verified_chk2"], expected_chk2)
                    self.assertEqual(receipt["served_model_verified_chk2"], expected_chk2)
                    turn1_conflict = (
                        scenario.startswith("followup_repaired_foreign_") or scenario.endswith("_foreign_closed")
                    )
                    expected_turn1_models = [model] if followup or expected_chk2 else []
                    if turn1_conflict:
                        expected_turn1_models.append("other-model")
                    expected_turn2_models = [model] if followup and (expected_chk2 or turn1_conflict) else []
                    self.assertEqual(receipt["turn1"]["summary"]["served_models"], expected_turn1_models)
                    self.assertEqual(receipt["turn1"]["summary"]["route_verified"], expected_turn1_models == [model])
                    self.assertEqual(receipt["served_models"], expected_turn1_models)
                    self.assertEqual(cli["served_models"], expected_turn1_models)
                    self.assertEqual(receipt["turn2"]["executed"], followup)
                    if followup:
                        self.assertEqual(receipt["turn2"]["summary"]["served_models"], expected_turn2_models)
                        self.assertEqual(receipt["turn2"]["summary"]["route_verified"], expected_turn2_models == [model])
                    if scenario == "cancel_idless_tagged_closed":
                        summary = receipt["turn1"]["summary"]
                        self.assertEqual(summary["usage_event_count"], 1)
                        self.assertTrue(summary["event_frames_complete"])
                    if scenario.startswith("followup_reused_"):
                        summary = receipt["turn2"]["summary"]
                        self.assertEqual(summary["usage_event_count"], 0)
                        self.assertFalse(summary["event_frames_complete"])
                    if scenario == "cancel_idless_tagged_closed":
                        telemetry = receipt["telemetry"]
                        self.assertEqual(telemetry["usage_source"], "events_slice")
                        self.assertTrue(telemetry["reconciliation_verified"])
                        self.assertEqual(telemetry["turn_1_delta_total_tokens"], 1050)
                    if scenario.startswith("followup_late_after_start_"):
                        self.assertEqual(receipt["turn1"]["summary"]["usage_event_count"], 5)
                        self.assertEqual(receipt["turn2"]["summary"]["usage_event_count"], 1)
                        self.assertTrue(receipt["turn2"]["summary"]["event_frames_complete"])
                    if scenario == "followup_repaired_conflicting_closed":
                        self.assertFalse(receipt["turn2"]["summary"]["event_frames_complete"])
                        self.assertEqual(receipt["telemetry"]["usage_source"], "acp_response_usage")
                    if final_read_error:
                        summary = receipt["turn1"]["summary"]
                        self.assertEqual(summary["usage_event_count"], 1)
                        self.assertEqual(summary["per_call_usage"][0]["total_tokens"], 1050)
                        self.assertEqual(summary["tool_call_count"], 1)
                        self.assertTrue(summary["python_executed"])
                    if shutdown_unconfirmed:
                        summary = receipt["turn2" if followup else "turn1"]["summary"]
                        self.assertEqual(summary["usage_event_count"], 1)
                        self.assertEqual(summary["tool_call_count"], 1)
                        self.assertTrue(summary["python_executed"])
                    if followup and (shutdown_unconfirmed or delayed_close):
                        self.assertEqual(receipt["post_turn2"]["reason"], "acp_shutdown_unconfirmed")
                    if delayed_close:
                        self.assertEqual(receipt["acp_exit_code"], 0)
                    if scenario == "followup_delayed_close":
                        self.assertEqual([call[0] for call in operations.mock_calls], ["export", "rollback"])
                        self.assertEqual(receipt["t2_candidate_export"], {
                            "ok": True, "path": archive_path, "sha256": "a" * 64,
                            "bytes": 123, "error": None,
                        })
                    self.assertEqual(
                        receipt["post_turn2"]["rollback_applied"],
                        turn2_status == "cancelled" and not shutdown_unconfirmed,
                    )

    def test_attribute_late_turn1_usage_prompt_boundary_with_resetting_turn_ids(self) -> None:
        model = "gemini-4-neon"
        usage = {
            "inputTokens": 100,
            "cachedReadTokens": 0,
            "cachedWriteTokens": 0,
            "outputTokens": 20,
            "thoughtTokens": 0,
            "totalTokens": 120,
        }
        turn1_events = [
            {"type": "user.message", "data": {"content": "Solve task"}},
            {"type": "assistant.turn_start", "data": {"turnId": "0", "model": model}},
            {"type": "assistant.usage", "data": {"turnId": "0", "model": model, **usage}},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            {"type": "assistant.turn_start", "data": {"turnId": "1", "model": model}},
            {"type": "assistant.turn_end", "data": {"turnId": "1"}},
        ]
        late_t1_a = {"type": "assistant.usage", "data": {"turnId": "0", "model": model, **usage}}
        late_t1_b = {
            "type": "session.usage_record",
            "data": {"turnId": "1", "usage": {"turnId": "1", "model": "other-model"}},
        }
        boundary = {"type": "user.message", "data": {"content": "Repair task"}}
        t2_events = [
            {"type": "assistant.turn_start", "data": {"turnId": "0", "model": model}},
            {"type": "assistant.usage", "data": {"turnId": "0", "model": model, **usage}},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            {"type": "assistant.turn_start", "data": {"turnId": "1", "model": model}},
            {"type": "assistant.usage", "data": {"turnId": "1", "model": model, **usage}},
        ]

        # 1. Prompt boundary cleanly splits pre-boundary late Turn-1 usage from resetting Turn-2 "0"/"1" usage
        untagged = {"type": "session.usage_record", "data": {"modelMetrics": {"other-model": {}}}}
        late, followup, unassigned = driver._attribute_late_turn1_usage(
            turn1_events, [late_t1_a, untagged, late_t1_b, boundary, *t2_events]
        )
        self.assertEqual(late, [late_t1_a, late_t1_b])
        self.assertEqual(followup, [boundary, *t2_events])
        self.assertEqual(unassigned, [untagged])

        # 2. Without user.message boundary, reused turnId "0" fails closed: ambiguous frames leave Turn-2 evidence
        late_no_b, followup_no_b, unassigned = driver._attribute_late_turn1_usage(turn1_events, t2_events)
        self.assertEqual(late_no_b, [])
        self.assertEqual(followup_no_b, [])
        self.assertEqual(unassigned, t2_events)

        # 2b. Mixed IDs without user.message: only the reused frame is dropped; distinct frames stay Turn 2
        late_t1_one = {"type": "assistant.usage", "data": {"turnId": "1", "model": model, **usage}}
        reused_frame = t2_events[:3]
        distinct_frame = [
            {"type": "assistant.turn_start", "data": {"turnId": "t2", "model": model}},
            {"type": "assistant.usage", "data": {"turnId": "t2", "model": model, **usage}},
            {"type": "assistant.message", "data": {"content": "Fixed."}},
            {"type": "assistant.turn_end", "data": {"turnId": "t2"}},
        ]
        late_mixed, followup_mixed, unassigned_mixed = driver._attribute_late_turn1_usage(
            turn1_events, [late_t1_one, *reused_frame, *distinct_frame],
        )
        self.assertEqual(late_mixed, [late_t1_one])
        self.assertEqual(followup_mixed, distinct_frame)
        self.assertEqual(unassigned_mixed, reused_frame)

        # 3. Duplicate user.message or turn_start before user.message fails closed
        self.assertEqual(
            driver._attribute_late_turn1_usage(turn1_events, [boundary, boundary, *t2_events]),
            ([], [], []),
        )
        self.assertEqual(
            driver._attribute_late_turn1_usage(
                turn1_events,
                [{"type": "assistant.turn_start", "data": {"turnId": "2"}}, boundary, *t2_events],
            ),
            ([], [], []),
        )

    def test_followup_route_and_tokens_reject_each_malformed_id(self) -> None:
        model = "gemini-4-neon"
        for kind, location in (
            ("assistant.turn_start", "event"),
            ("assistant.turn_start", "data"),
            ("assistant.turn_end", "event"),
            ("assistant.turn_end", "data"),
            ("assistant.usage", "event"),
            ("assistant.usage", "data"),
            ("session.usage_record", "event"),
            ("session.usage_record", "data"),
            ("session.usage_record", "usage"),
        ):
            for status in ("ok", "cancelled"):
                with self.subTest(kind=kind, location=location, status=status):
                    start = {"type": "assistant.turn_start", "data": {"turnId": "0", "model": model}}
                    usage = {"type": "assistant.usage", "data": {
                        "turnId": "0", "model": model, **_usage(inputTokens=10, outputTokens=5),
                    }}
                    end = {"type": "assistant.turn_end", "data": {"turnId": "0"}}
                    record = {"type": "session.usage_record", "data": {"usage": {
                        "turnId": "0", "model": model, **_usage(inputTokens=20, outputTokens=7),
                    }}}
                    target = next(ev for ev in (start, usage, end, record) if ev["type"] == kind)
                    container = {"event": target, "data": target["data"],
                                 "usage": target["data"].get("usage")}[location]
                    if location != "event":
                        target["turnId"] = "0"
                    evidence = [start, usage, record, end] if kind == record["type"] else [start, usage, end]
                    for explicit_id in ("", "1", "0"):
                        with self.subTest(turn_id=explicit_id):
                            container["turnId"] = explicit_id
                            summary = driver._summarize_events_slice(
                                evidence, {"result": {"stopReason": "end_turn"}},
                                followup=True, turn_status=status, requested_model=model,
                            )
                            self.assertEqual(summary["route_verified"], explicit_id == "0")
                            self.assertEqual(summary["event_frames_complete"], explicit_id == "0")

    def test_cli_cancelled_turn2_with_resetting_turn_ids_and_late_turn1_usage(self) -> None:
        model = "gemini-4-neon"
        script = textwrap.dedent("""
            import json, os, pathlib, sys
            MODE, MODEL = sys.argv[1], sys.argv[2]
            EVENTS = pathlib.Path(os.environ["COPILOT_HOME"]) / "session-state" / "s-reset" / "events.jsonl"
            EVENTS.parent.mkdir(parents=True, exist_ok=True)
            USAGE = {
                "inputTokens": 1000, "cachedReadTokens": 0, "cachedWriteTokens": 0,
                "outputTokens": 50, "thoughtTokens": 0, "totalTokens": 1050,
            }
            LATE_USAGE = {**USAGE, "inputTokens": 20, "outputTokens": 2, "totalTokens": 22}
            REPAIR_USAGE = {**USAGE, "inputTokens": 200, "outputTokens": 30, "totalTokens": 230}
            turn = 0
            pending_id = None
            for line in sys.stdin:
                msg = json.loads(line)
                mid, method = msg.get("id"), msg.get("method")
                if method == "initialize":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"agentInfo": {"name": "fake"}}}), flush=True)
                elif method == "session/new":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s-reset"}}), flush=True)
                elif method == "session/prompt":
                    turn += 1
                    with EVENTS.open("a", encoding="utf-8") as fh:
                        if turn == 1:
                            fh.write(json.dumps({"type": "user.message", "data": {"content": "Turn 1"}}) + "\\n")
                            fh.write(json.dumps({"type": "assistant.turn_start", "data": {"turnId": "0", "model": MODEL}}) + "\\n")
                            fh.write(json.dumps({"type": "assistant.usage", "data": {"turnId": "0", "model": MODEL, **USAGE}}) + "\\n")
                            fh.write(json.dumps({"type": "assistant.turn_end", "data": {"turnId": "0"}}) + "\\n")
                        else:
                            if MODE in ("reset_late_same", "reset_late_foreign"):
                                late_model = "other-model" if MODE == "reset_late_foreign" else MODEL
                                fh.write(json.dumps({"type": "assistant.usage", "data": {"turnId": "0", "model": late_model, **LATE_USAGE}}) + "\\n")
                            if MODE == "reset_unassigned":
                                fh.write(json.dumps({"type": "session.usage_record", "data": {"modelMetrics": {"other-model": {}}}}) + "\\n")
                            if MODE != "reset_no_boundary":
                                fh.write(json.dumps({"type": "user.message", "data": {"content": "Turn 2"}}) + "\\n")
                            fh.write(json.dumps({"type": "assistant.turn_start", "data": {"turnId": "0", "model": MODEL}}) + "\\n")
                            fh.write(json.dumps({"type": "assistant.usage", "data": {"turnId": "0", "model": MODEL, **REPAIR_USAGE}}) + "\\n")
                    if turn == 1:
                        checkpoint = {
                            **USAGE, "inputTokens": 1020, "outputTokens": 52, "totalTokens": 1072,
                        } if MODE in ("reset_late_same", "reset_late_foreign") else USAGE
                        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": checkpoint}}), flush=True)
                    else:
                        pending_id = mid
                elif method == "session/cancel" and pending_id is not None:
                    with EVENTS.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"type": "assistant.turn_end", "data": {"turnId": "0"}}) + "\\n")
                        if MODE == "reset_malformed":
                            for kind, data in (
                                ("assistant.turn_start", {"turnId": [], "model": MODEL}),
                                ("assistant.usage", {"turnId": [], "model": MODEL, **REPAIR_USAGE}),
                                ("assistant.turn_end", {"turnId": []}),
                            ):
                                fh.write(json.dumps({"type": kind, "data": data}) + "\\n")
                    print(json.dumps({"jsonrpc": "2.0", "id": pending_id, "result": {"stopReason": "end_turn", "usage": REPAIR_USAGE}}), flush=True)
                    pending_id = None
        """)
        orig_acp_client = driver.ACPClient
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            server = root / "fake_reset_cancel_acp.py"
            server.write_text(script, encoding="utf-8")
            ws = root / "ws"
            ws.mkdir()
            prompt = root / "prompt.txt"
            prompt.write_text("synthetic", encoding="utf-8")
            receipt_path = root / "receipt.json"
            outputs = [{"relpath": "output/test.csv", "size_bytes": 100}]
            manifest = {
                "elapsed_ms": 1.0, "budget_exceeded": False, "inventory_complete": True,
                "counts": {"outputs": 1}, "outputs": outputs, "structured_inputs": ["inputs/test.csv"],
            }

            for scenario, expected_chk2, expected_t1_models, expected_t2_models in (
                ("reset_late_same", True, [model], [model]),
                ("reset_late_foreign", False, [model, "other-model"], [model]),
                ("reset_unassigned", False, [model], [model]),
                ("reset_malformed", False, [model], []),
                ("reset_no_boundary", False, [model], []),
            ):
                with self.subTest(scenario=scenario):
                    def _factory(_cmd, *, cwd, env, _scenario=scenario):
                        return orig_acp_client([sys.executable, str(server), _scenario, model], cwd=cwd, env=env)

                    with (
                        mock.patch.object(driver, "find_copilot_exe", return_value=sys.executable),
                        mock.patch.object(driver, "get_personal_token", return_value="fake-token"),
                        mock.patch.object(driver, "_resolve_helper_file", return_value=server),
                        mock.patch.object(
                            driver, "inject_container_helpers",
                            return_value={"ok": True, "_host_backup": dict.fromkeys(driver._BACKUP_NAMES, "")},
                        ),
                        mock.patch.object(driver, "run_container_readiness", return_value={"passed": True, "telemetry": {"check_wall_ms": 1.0}}),
                        mock.patch.object(driver, "run_container_manifest", return_value=manifest),
                        mock.patch.object(driver, "run_container_snapshot", return_value={"snapshotted_outputs": outputs}),
                        mock.patch.object(driver, "run_container_rollback", return_value={
                            "rollback_complete": True, "restored_files": [], "deleted_new_files": [], "failures": [],
                        }),
                        mock.patch.object(driver, "cleanup_container_snapshot", return_value=True),
                        mock.patch.object(driver, "ACPClient", side_effect=_factory),
                        redirect_stdout(io.StringIO()),
                    ):
                        exit_code = driver.main([
                            "--task-container", "offline", "--workdir", str(ws), "--prompt-file", str(prompt),
                            "--out-receipt", str(receipt_path), "--model", model,
                            "--mode", "verify", "--sub-deadline-cap-s", "1",
                            "--usage-accounting-mode", "per_turn",
                        ])

                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    no_boundary = scenario == "reset_no_boundary"
                    self.assertEqual(exit_code, int(scenario not in ("reset_late_same", "reset_no_boundary")))
                    self.assertEqual(receipt["turn1"]["status"], "ok")
                    self.assertEqual(receipt["turn2"]["status"], "cancelled")
                    self.assertEqual(receipt["served_model_verified_chk2"], expected_chk2)
                    self.assertEqual(receipt["turn1"]["summary"]["served_models"], expected_t1_models)
                    self.assertEqual(receipt["turn2"]["summary"]["served_models"], expected_t2_models)
                    self.assertEqual(receipt["turn2"]["summary"]["usage_event_count"], 0 if no_boundary else 1)
                    telemetry = receipt["telemetry"]
                    complete = not no_boundary and scenario != "reset_malformed"
                    self.assertEqual(receipt["turn2"]["summary"]["event_frames_complete"], complete)
                    self.assertEqual(telemetry["usage_source"], "events_slice" if complete else "acp_response_usage")
                    self.assertEqual(telemetry["turn_1_delta_total_tokens"],
                                     1072 if scenario in ("reset_late_same", "reset_late_foreign") else 1050)
                    self.assertEqual(telemetry["turn_2_delta_total_tokens"], 230)
                    self.assertTrue(receipt["post_turn2"]["rollback_applied"])

    def test_cancelled_followup_partition_preserves_turn_ownership(self) -> None:
        model = "gemini-4-neon"
        end_resp = {"result": {"stopReason": "end_turn"}}
        cancel_resp = {"result": {"stopReason": "cancelled"}}

        def frame(turn_id: str) -> list[dict]:
            return [
                {"type": "assistant.turn_start", "data": {"turnId": turn_id}},
                {"type": "assistant.usage", "data": _usage(
                    turnId=turn_id, model=model, inputTokens=100, outputTokens=20,
                )},
                {"type": "assistant.turn_end", "data": {"turnId": turn_id}},
            ]

        turn1 = frame("0")
        turn1_summary = driver._summarize_events_slice(turn1, end_resp, requested_model=model)
        late_usage = {"type": "session.usage_record", "data": {
            "model": "ignored-envelope-model", "usage": turn1[1]["data"],
        }}
        late_reply = {"type": "assistant.message", "turnId": "0", "data": {"content": "Done."}}
        boundary = {"type": "user.message", "data": {"content": "Repair."}}
        frame2 = frame("1")
        empty_tail = {"type": "assistant.turn_start", "data": {"turnId": "2"}}

        def summarize(events):
            t1, t2, _, unassigned_ok = driver._summarize_followup(
                turn1_summary, turn1, events, events, end_resp, cancel_resp,
                turn2_status="cancelled", model=model, shutdown_confirmed=True,
            )
            self.assertEqual(t1["served_models"], [model])
            self.assertEqual(t1["usage_event_count"], 2)
            return t2, unassigned_ok

        for shape, events in (
            ("open_with_usage", frame2[:2]),
            ("closed", frame2),
            ("empty_tail", [*frame2, empty_tail]),
        ):
            for prompt in ([], [boundary]):
                with self.subTest(shape=shape, explicit_boundary=bool(prompt)):
                    summary, unassigned_ok = summarize([late_usage, late_reply, *prompt, *events])
                    self.assertTrue(unassigned_ok)
                    self.assertTrue(summary["route_verified"])
                    self.assertEqual(summary["usage_event_count"], 1)
                    summary, _ = summarize([late_usage, *prompt, events[0], late_reply, *events[1:]])
                    self.assertEqual(summary["route_verified"], not prompt)

        reused_tool = {"type": "tool.execution_start", "data": {"arguments": {"command": "ls"}}}
        distinct_tool = {"type": "tool.execution_start", "data": {"arguments": {"command": "python check.py"}}}
        for reused_tail in ([], turn1[1:]):
            for tail in ([], [empty_tail]):
                with self.subTest(reused_frame_closed=bool(reused_tail), open_tail=bool(tail)):
                    events = [turn1[0], reused_tool, *reused_tail, *frame2[:2], distinct_tool, frame2[2], *tail]
                    _, summary, _, _ = driver._summarize_followup(
                        turn1_summary, turn1, events, events,
                        end_resp, cancel_resp, turn2_status="cancelled", model=model,
                        shutdown_confirmed=True,
                    )
                    self.assertFalse(summary["route_verified"])
                    self.assertEqual(summary["served_models"], [])
                    self.assertEqual(summary["usage_event_count"], 1)
                    self.assertEqual(summary["per_call_usage"][0]["input_tokens"], 100)
                    self.assertEqual(summary["event_frames_complete"], not tail)
                    self.assertEqual(summary["tool_call_count"], 1)
                    self.assertTrue(summary["python_executed"])

        for key in ("model", "modelId", "selectedModel", "newModel", "previousModel"):
            for envelope in ("event", "data"):
                for name in (model, "foreign-model", ""):
                    metrics = {"type": "session.usage_record", "data": {"modelMetrics": {model: {}}}}
                    if envelope == "event":
                        metrics[key] = name
                    else:
                        metrics["data"][key] = name
                    for placement, events in (
                        ("unassigned", [metrics, boundary, *frame2]),
                        ("open", [boundary, *frame2[:2], metrics]),
                        ("closed", [boundary, *frame2, metrics]),
                        ("before_empty_tail", [boundary, *frame2, metrics, empty_tail]),
                    ):
                        with self.subTest(key=key, envelope=envelope, name=name, placement=placement):
                            summary, unassigned_ok = summarize([late_usage, *events])
                            self.assertEqual(summary["route_verified"], name == model or placement == "unassigned")
                            self.assertEqual(unassigned_ok, name == model or placement != "unassigned")
                            self.assertEqual(summary["usage_event_count"], 1)

    def test_pr8_hrlcc_cancelled_turn2_chk2_attribution_and_negative_controls(self) -> None:
        model = "gemini-4-neon"
        cancel_resp = {"result": {"stopReason": "cancelled"}}
        end_resp = {"result": {"stopReason": "end_turn"}}

        def _make_closed_frames(count: int, *, use_record: bool = False) -> list[dict[str, object]]:
            rows: list[dict[str, object]] = []
            for idx in range(count):
                tid = str(idx)
                rows.append({"type": "assistant.turn_start", "data": {"turnId": tid}})
                u_payload = _usage(
                    turnId=tid,
                    model=model,
                    inputTokens=1000 + idx * 10,
                    outputTokens=50 + idx,
                    cacheReadTokens=500,
                )
                if use_record:
                    rows.append({
                        "type": "session.usage_record",
                        "data": {"turnId": tid, "usage": u_payload},
                    })
                else:
                    rows.append({"type": "assistant.usage", "data": u_payload})
                rows.append({"type": "assistant.turn_end", "data": {"turnId": tid}})
            return rows

        # 1. Sanitized HRLCC-shaped 14-frame resetting-turnId Turn-2 cancellation replay
        #    with late Turn-1 usage (both closed-tail and zero-usage interrupted open-tail).
        turn1_events = [
            {"type": "user.message", "data": {"content": "turn1"}},
            {"type": "assistant.turn_start", "data": {"turnId": "0"}},
            {"type": "assistant.usage", "data": _usage(turnId="0", model=model, inputTokens=800, outputTokens=40)},
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
        ]
        turn1_summary = driver._summarize_events_slice(
            turn1_events, end_resp, turn_status="ok", requested_model=model,
        )
        late_t1 = {
            "type": "assistant.usage",
            "data": _usage(turnId="0", model=model, inputTokens=20, outputTokens=5),
        }
        frames_14 = _make_closed_frames(14)
        for variant, tail_events, expected_complete in (
            ("closed_14_frames", [], True),
            ("interrupted_open_tail_14_frames", [{"type": "assistant.turn_start", "data": {"turnId": "14"}}], False),
            (
                "interrupted_named_open_tail_14_frames",
                [{"type": "assistant.turn_start", "data": {"turnId": "14", "model": model}}],
                False,
            ),
            (
                "closed_14_frames_with_metrics",
                [{"type": "session.usage_record", "data": {"modelMetrics": {model: {}}}}],
                True,
            ),
        ):
            with self.subTest(variant=variant):
                route_events = [
                    late_t1,
                    {"type": "user.message", "data": {"content": "repair"}},
                    *frames_14,
                    *tail_events,
                ]
                t1_sum, t2_sum, _legacy, unassigned_ok = driver._summarize_followup(
                    turn1_summary,
                    turn1_events,
                    route_events,
                    route_events,
                    end_resp,
                    cancel_resp,
                    turn2_status="cancelled",
                    model=model,
                    shutdown_confirmed=True,
                )
                self.assertTrue(unassigned_ok)
                self.assertEqual(t1_sum["served_models"], [model])
                self.assertEqual(t1_sum["usage_event_count"], 2)
                self.assertEqual(t2_sum["served_models"], [model])
                self.assertTrue(t2_sum["route_verified"])
                self.assertEqual(t2_sum["usage_event_count"], 14)
                self.assertEqual(t2_sum["event_frames_complete"], expected_complete)

        # 2. Hard fail-closed negative invariants on cancelled turns.
        base_2 = _make_closed_frames(2)
        negative_cases = [
            (
                "frame1_zero_completed_with_model_and_metrics",
                [
                    {"type": "assistant.turn_start", "data": {"turnId": "0", "model": model}},
                    {"type": "session.usage_record", "data": {"modelMetrics": {model: {}}}},
                ],
                cancel_resp,
                True,
            ),
            (
                "foreign_model_in_interrupted_open_tail",
                [*base_2, {"type": "assistant.turn_start", "data": {"turnId": "2", "model": "other-model"}}],
                cancel_resp,
                True,
            ),
            (
                "malformed_model_in_interrupted_open_tail",
                [*base_2, {"type": "assistant.turn_start", "data": {"turnId": "2", "model": "   "}}],
                cancel_resp,
                True,
            ),
            (
                "foreign_model_in_model_metrics",
                [*base_2, {"type": "session.usage_record", "data": {"modelMetrics": {model: {}, "other-model": {}}}}],
                cancel_resp,
                True,
            ),
            (
                "open_tail_usage_without_model",
                [
                    *base_2,
                    {"type": "assistant.turn_start", "data": {"turnId": "2"}},
                    {"type": "assistant.usage", "data": _usage(turnId="2", inputTokens=10, outputTokens=5)},
                ],
                cancel_resp,
                True,
            ),
            (
                "open_tail_conflicting_turn_id_usage",
                [
                    *base_2,
                    {"type": "assistant.turn_start", "data": {"turnId": "2"}},
                    {"type": "assistant.usage", "data": _usage(turnId="1", model=model, inputTokens=10, outputTokens=5)},
                ],
                cancel_resp,
                True,
            ),
            (
                "open_tail_conflicting_turn_id_message",
                [
                    *base_2,
                    {"type": "assistant.turn_start", "data": {"turnId": "2"}},
                    {"type": "assistant.message", "data": {"turnId": "1", "content": "conflict"}},
                ],
                cancel_resp,
                True,
            ),
            (
                "nested_double_open_frame_without_turn_end",
                [
                    *base_2,
                    {"type": "assistant.turn_start", "data": {"turnId": "2"}},
                    {"type": "assistant.turn_start", "data": {"turnId": "3"}},
                ],
                cancel_resp,
                True,
            ),
            (
                "closed_zero_usage_frame_before_open_tail",
                [
                    *base_2,
                    {"type": "assistant.turn_start", "data": {"turnId": "2", "model": model}},
                    {"type": "assistant.turn_end", "data": {"turnId": "2", "model": model}},
                    {"type": "assistant.turn_start", "data": {"turnId": "3"}},
                ],
                cancel_resp,
                True,
            ),
            ("closed_stop_reason_max_tokens", base_2, {"result": {"stopReason": "max_tokens"}}, True),
            ("closed_stop_reason_missing", base_2, {"result": {}}, True),
            ("closed_acp_resp_none", base_2, None, True),
            (
                "open_tail_stop_reason_max_tokens",
                [*base_2, {"type": "assistant.turn_start", "data": {"turnId": "2"}}],
                {"result": {"stopReason": "max_tokens"}},
                True,
            ),
            (
                "open_tail_stop_reason_end_turn",
                [*base_2, {"type": "assistant.turn_start", "data": {"turnId": "2"}}],
                end_resp,
                True,
            ),
            (
                "open_tail_stop_reason_missing",
                [*base_2, {"type": "assistant.turn_start", "data": {"turnId": "2"}}],
                {"result": {}},
                True,
            ),
            (
                "open_with_usage_stop_reason_max_tokens",
                [
                    {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                    {"type": "assistant.usage", "data": _usage(turnId="0", model=model, inputTokens=10, outputTokens=5)},
                ],
                {"result": {"stopReason": "max_tokens"}},
                True,
            ),
            (
                "open_with_usage_stop_reason_missing_in_resp",
                [
                    {"type": "assistant.turn_start", "data": {"turnId": "0"}},
                    {"type": "assistant.usage", "data": _usage(turnId="0", model=model, inputTokens=10, outputTokens=5)},
                ],
                {"result": {}},
                True,
            ),
            ("closed_shutdown_unconfirmed", base_2, cancel_resp, False),
            (
                "open_tail_shutdown_unconfirmed",
                [*base_2, {"type": "assistant.turn_start", "data": {"turnId": "2"}}],
                cancel_resp,
                False,
            ),
        ]
        for label, evs, resp, shutdown_ok in negative_cases:
            for followup in (False, True):
                with self.subTest(label=label, followup=followup):
                    summary = driver._summarize_events_slice(
                        evs,
                        resp,
                        followup=followup,
                        turn_status="cancelled",
                        requested_model=model,
                        shutdown_confirmed=shutdown_ok,
                    )
                    self.assertFalse(summary["route_verified"])
                    self.assertEqual(summary["served_models"], [])


if __name__ == "__main__":
    unittest.main()
