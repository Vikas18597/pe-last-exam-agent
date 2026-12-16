"""Offline unit tests for tools/acp telemetry reconciliation, default-OFF driver, and manifest guards."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
import zipfile

from tools.acp import (
    DEFAULT_MODE,
    Stage2Pricing,
    acp_single_session_driver as driver,
    build_episode_telemetry,
    reconcile_session_usage,
    workspace_manifest as wm,
)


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
        }
        t2 = {
            "inputTokens": 1_500_000,
            "cachedReadTokens": 1_280_000,
            "cachedWriteTokens": 60_000,
            "outputTokens": 25_000,
            "thoughtTokens": 7_000,
        }
        t3 = {
            "inputTokens": 2_250_000,
            "cachedReadTokens": 2_010_000,
            "cachedWriteTokens": 65_000,
            "outputTokens": 31_000,
            "thoughtTokens": 9_500,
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
        t1 = {"inputTokens": 2_000_000, "cachedReadTokens": 1_500_000, "outputTokens": 40_000, "thoughtTokens": 10_000}
        t2 = {"inputTokens": 600_000, "cachedReadTokens": 580_000, "outputTokens": 6_000, "thoughtTokens": 1_500}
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
        t1 = {"inputTokens": 0, "cachedReadTokens": 0, "outputTokens": 0, "thoughtTokens": 0}
        t2 = {"inputTokens": 100_000, "cachedReadTokens": 90_000, "outputTokens": 1_000, "thoughtTokens": 200}
        rec = reconcile_session_usage([t1, t2], accounting_mode="auto")
        self._assert_zero_double_count_invariant(rec)
        self.assertEqual(rec["turn_1_delta_stage2_usd"], 0.0)
        self.assertIsNone(rec["turn_1_delta_cache_read_ratio"])
        self.assertEqual(rec["turn_2_delta_input_tokens"], 100_000)
        self.assertEqual(rec["added_token_cost_pct"], 0.0)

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
        t1 = {"inputTokens": 4_000_000, "cachedReadTokens": 3_500_000, "outputTokens": 100_000, "thoughtTokens": 20_000}
        t2_drop = {"inputTokens": 900_000, "cachedReadTokens": 850_000, "outputTokens": 8_000, "thoughtTokens": 1_200}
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

    def test_custom_stage2_pricing_preserves_exact_reconciliation(self) -> None:
        custom = Stage2Pricing(
            uncached_input_per_m=2.0,
            cached_read_per_m=0.20,
            output_per_m=10.0,
        )
        t1 = {"inputTokens": 1_000_000, "cachedReadTokens": 500_000, "outputTokens": 10_000}
        t2 = {"inputTokens": 1_500_000, "cachedReadTokens": 900_000, "outputTokens": 15_000}
        rec = reconcile_session_usage([t1, t2], accounting_mode="cumulative", pricing=custom)
        self._assert_zero_double_count_invariant(rec)
        # Turn 1: 0.5M*2.0 + 0.5M*0.2 + 0.01M*10.0 = 1.0 + 0.1 + 0.1 = 1.2
        # Turn 2 delta: 0.1M*2.0 + 0.4M*0.2 + 0.005M*10.0 = 0.2 + 0.08 + 0.05 = 0.33
        self.assertAlmostEqual(rec["turn_1_delta_stage2_usd"], 1.20, places=9)
        self.assertAlmostEqual(rec["turn_2_delta_stage2_usd"], 0.33, places=9)
        self.assertAlmostEqual(rec["session_total_stage2_usd"], 1.53, places=9)
        self.assertEqual(rec["added_token_cost_pct"], 27.5)
        self.assertEqual(rec["pricing"]["output_per_m"], 10.0)

    def test_build_episode_telemetry_auto_detects_events_vs_acp_response(self) -> None:
        # Case 1: ACP response cumulative payloads (usage_event_count == 0)
        t1_sum = driver._summarize_events_slice([], {"result": {"usage": SDS_TURN1_USAGE}})
        t2_sum = driver._summarize_events_slice([], {"result": {"usage": SDS_TURN2_CUMULATIVE_USAGE}})
        tel_acp = build_episode_telemetry(t1_sum, t2_sum, turn2_executed=True, accounting_mode="auto")
        self._assert_zero_double_count_invariant(tel_acp)
        self.assertEqual(tel_acp["usage_accounting_mode"], "cumulative")
        self.assertEqual(tel_acp["added_token_cost_pct"], 7.34)

        # Case 2: Sliced events.jsonl assistant.usage events (already per-turn)
        t1_ev = [{"type": "assistant.usage", "data": {"model": "gemini-4-hydrogen", "inputTokens": 100_000, "cacheReadTokens": 80_000, "outputTokens": 2_000}}]
        t2_ev = [{"type": "assistant.usage", "data": {"model": "gemini-4-hydrogen", "inputTokens": 120_000, "cacheReadTokens": 115_000, "outputTokens": 3_000}}]
        t1_ev_sum = driver._summarize_events_slice(t1_ev, None)
        t2_ev_sum = driver._summarize_events_slice(t2_ev, None)
        tel_ev = build_episode_telemetry(t1_ev_sum, t2_ev_sum, turn2_executed=True, accounting_mode="auto")
        self._assert_zero_double_count_invariant(tel_ev)
        self.assertEqual(tel_ev["usage_accounting_mode"], "per_turn")
        self.assertEqual(tel_ev["session_total_input_tokens"], 220_000)
        self.assertEqual(tel_ev["session_total_output_tokens"], 5_000)


class TestDefaultOffBaselineParity(unittest.TestCase):
    """Proves Turn-2 verification is strictly default-OFF and preserves byte-identical workspace."""

    def test_cli_and_api_default_mode_is_control(self) -> None:
        self.assertEqual(DEFAULT_MODE, "control")
        sig = inspect.signature(driver.run_acp_episode)
        self.assertEqual(sig.parameters["mode"].default, "control")
        parsed = driver._parse_args(["--task-container", "c1", "--prompt-file", "p.txt"])
        self.assertEqual(parsed.mode, "control")
        self.assertEqual(parsed.usage_accounting_mode, "auto")

    def _write_fake_acp_server(self, path: Path, prompt_log_path: Path) -> None:
        """Write a minimal JSON-RPC 2.0 ACP server script that records prompts & returns cumulative usage."""
        script = textwrap.dedent(f"""\
            import json
            import pathlib
            import sys

            PROMPT_LOG = pathlib.Path({str(prompt_log_path)!r})
            SESSION_ID = "fake-acp-session-001"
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
                    sys.stdout.write(json.dumps(resp) + "\\n")
                    sys.stdout.flush()
                elif method == "session/prompt":
                    prompt_count += 1
                    with PROMPT_LOG.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({{"turn": prompt_count, "params": msg.get("params")}}) + "\\n")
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
                        "result": {{"stopReason": "end_turn", "usage": usage}},
                    }}
                    sys.stdout.write(json.dumps(resp) + "\\n")
                    sys.stdout.flush()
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
        post_turn2_hook=None,
    ) -> dict:
        orig_acp_client = driver.ACPClient

        def _fake_client_factory(_cmd, *, cwd, env):
            return orig_acp_client([sys.executable, str(fake_server)], cwd=cwd, env=env)

        snapshot_calls: list[int] = []

        def _local_snapshot(_tb, _tc, _wd, snapshot_dir=None):
            snapshot_calls.append(1)
            return wm.snapshot_outputs(ws, snap_dir, initial_snapshot=init_snap)

        def _local_rollback(_tb, _tc, _wd, snapshot_dir=None):
            return wm.rollback_outputs(ws, snap_dir)

        def _local_manifest(_tb, _tc, _wd, budget_ms=50.0):
            return wm.build_workspace_manifest(ws, initial_snapshot=init_snap, budget_ms=budget_ms)

        kwargs = dict(
            task_container="offline-test-container",
            workdir=str(ws),
            turn1_prompt="Solve synthetic task",
            wall_clock_cap_s=600.0,
            post_turn2_hook=post_turn2_hook,
        )
        if mode is not None:
            kwargs["mode"] = mode

        with (
            mock.patch.object(driver, "find_copilot_exe", return_value=sys.executable),
            mock.patch.object(driver, "get_personal_token", return_value="fake-token"),
            mock.patch.object(driver, "_resolve_helper_file", return_value=fake_server),
            mock.patch.object(driver, "inject_container_helpers", return_value={"ok": True}),
            mock.patch.object(driver, "run_container_readiness", return_value={"passed": True, "telemetry": {"check_wall_ms": 1.0}}),
            mock.patch.object(driver, "run_container_manifest", side_effect=_local_manifest),
            mock.patch.object(driver, "run_container_snapshot", side_effect=_local_snapshot),
            mock.patch.object(driver, "run_container_rollback", side_effect=_local_rollback),
            mock.patch.object(driver, "ACPClient", side_effect=_fake_client_factory),
        ):
            receipt = driver.run_acp_episode(**kwargs)
        receipt["_test_snapshot_calls"] = len(snapshot_calls)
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
            self.assertEqual(len(logged_prompts), 1)
            self.assertEqual(receipt["mode"], "control")
            self.assertFalse(receipt["turn2_opt_in"])
            self.assertFalse(receipt["turn2"]["executed"])
            self.assertEqual(receipt["turn2"]["status"], "skipped")
            self.assertEqual(receipt["interlude"]["trigger_reason"], "control_mode")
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
            (ws / "inputs" / "params.csv").write_text("k,v\nA,1\nB,2\n", encoding="utf-8")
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

            # 2. Corrupted Turn 2 -> automatic byte-identical rollback
            def _corrupt() -> None:
                deliverable.write_bytes(b"id,value\nBAD\n")
                (ws / "output" / "stray.csv").write_text("x\n1\n", encoding="utf-8")

            rec_rb = self._run_offline_episode(
                ws=ws,
                snap_dir=snap_dir,
                init_snap=init_snap,
                fake_server=fake_server,
                mode="verify",
                post_turn2_hook=_corrupt,
            )
            self.assertFalse(rec_rb["post_turn2"]["validated"])
            self.assertTrue(rec_rb["post_turn2"]["rollback_applied"])
            self.assertEqual(hashlib.sha256(deliverable.read_bytes()).hexdigest(), orig_sha)
            self.assertFalse((ws / "output" / "stray.csv").exists())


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

            man1 = wm.build_workspace_manifest(ws, initial_snapshot=init_snap, budget_ms=500.0)
            man2 = wm.build_workspace_manifest(ws, initial_snapshot=init_snap, budget_ms=500.0)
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

            # Simulated monotonic clock: t0=100.0, output check=100.010, first input=100.020,
            # second input crosses 50 ms deadline (100.055), remaining stay past deadline.
            ticks = iter([100.000, 100.010, 100.020, 100.055, 100.056, 100.057, 100.058])
            last_tick = [100.058]

            def _fake_monotonic() -> float:
                try:
                    val = next(ticks)
                    last_tick[0] = val
                    return val
                except StopIteration:
                    return last_tick[0]

            with mock.patch.object(wm.time, "monotonic", side_effect=_fake_monotonic):
                man = wm.build_workspace_manifest(ws, initial_snapshot=init_snap, budget_ms=50.0)

            self.assertTrue(man["budget_exceeded"])
            self.assertEqual(len(man["outputs"]), 1)
            self.assertEqual(len(man["inputs"]), 4)
            # Output and first input enriched before 50 ms; remaining 3 inputs emitted as "unknown"
            self.assertIsInstance(man["outputs"][0]["metadata"], dict)
            self.assertIsInstance(man["inputs"][0]["metadata"], dict)
            for rec in man["inputs"][1:]:
                self.assertEqual(rec["metadata"], "unknown")

    def test_trigger_boundaries_179s_skip_vs_180s_fire_and_max_one_turn(self) -> None:
        one_out_one_in = {
            "outputs": [{"relpath": "output/a.csv"}],
            "structured_inputs": [{"relpath": "inputs/b.xlsx"}],
        }
        two_outs_zero_in = {
            "outputs": [{"relpath": "output/a.csv"}, {"relpath": "output/b.md"}],
            "structured_inputs": [],
        }
        one_out_zero_in = {
            "outputs": [{"relpath": "output/a.csv"}],
            "structured_inputs": [],
        }
        zero_outs = {"outputs": [], "structured_inputs": [{"relpath": "inputs/b.pdf"}]}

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
        prompt = wm.build_verification_prompt(manifest, 240.0)
        self.assertIn("240 seconds", prompt)
        self.assertIn("Prompt & Exclusion Audit", prompt)
        self.assertIn("Source Coverage Audit", prompt)
        self.assertIn("Independent Numerical Recomputation", prompt)
        self.assertIn("sheets=['S1', 'S2']", prompt)
        self.assertIn("mark the evidence `unknown`", prompt)
        self.assertIn("NEVER delete, rename, restructure, or reformat", prompt)

    def test_symlink_escape_skipped_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            outside = Path(td) / "outside_secret.txt"
            ws.mkdir()
            outside.write_text("do_not_read", encoding="utf-8")
            (ws / "legit.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            link_path = ws / "escape_link.csv"
            try:
                os.symlink(outside, link_path)
            except (OSError, NotImplementedError):
                # Fallback check when Windows lacks symlink privilege; Linux CI always runs real symlink
                self.assertFalse(wm._is_within_root(os.path.realpath(str(ws)), os.path.realpath(str(outside))))
                return
            man = wm.build_workspace_manifest(ws, budget_ms=50.0)
            rels = [r["relpath"] for r in man["inputs"] + man["outputs"]]
            self.assertIn("legit.csv", rels)
            self.assertNotIn("escape_link.csv", rels)


if __name__ == "__main__":
    unittest.main()
