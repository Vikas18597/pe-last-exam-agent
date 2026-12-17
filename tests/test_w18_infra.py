"""Offline unit tests for Wave 18 non-behavioral infrastructure upgrades.

Covers:
  - Infra-1: Model-aware Stage-2 reference pricing table in ``tools/acp/telemetry.py``
  - Infra-3: Sanitized ``DHDT`` ``artifacts.json`` per-check extractor (prose-free)
"""

from __future__ import annotations

import json
import unittest

from tools.acp import dhdt_artifact_extractor as dhdt_ext
from tools.acp import telemetry


class TestInfra1ModelAwareStage2Pricing(unittest.TestCase):
    def test_neon_and_hydrogen_stage2_rates_exact(self) -> None:
        for default_arg in (None, "", "   "):
            m_def, r_def = telemetry.resolve_stage2_pricing(default_arg)
            self.assertEqual(m_def, "gemini-4-hydrogen")
            self.assertEqual(
                r_def,
                {"uncached_input_per_m": 1.50, "cached_read_per_m": 0.075, "output_per_m": 7.50},
            )

        for name in ("gemini-4-neon", "google-cloud/gemini-4-neon", "  GOOGLE-CLOUD/Gemini-4-Neon "):
            m_n, r_n = telemetry.resolve_stage2_pricing(name)
            self.assertEqual(m_n, "gemini-4-neon")
            self.assertEqual(
                r_n,
                {"uncached_input_per_m": 3.00, "cached_read_per_m": 0.15, "output_per_m": 15.00},
            )

        for high_tier in ("gemini-4-carbon", "google-cloud/gemini-4-argon", "claude-opus-5-5", "claude-opus-5.5"):
            _, r_hi = telemetry.resolve_stage2_pricing(high_tier)
            self.assertEqual(
                r_hi,
                {"uncached_input_per_m": 4.00, "cached_read_per_m": 0.20, "output_per_m": 20.00},
            )

        with self.assertRaises(ValueError):
            telemetry.resolve_stage2_pricing("unknown-model-xyz")

    def test_reconcile_session_usage_neon_prices_exactly_2x_hydrogen(self) -> None:
        t1 = {
            "inputTokens": 2_000_000,
            "cachedReadTokens": 1_500_000,
            "cachedWriteTokens": 0,
            "outputTokens": 100_000,
            "thoughtTokens": 25_000,
            "totalTokens": 2_100_000,
        }
        t2 = {
            "inputTokens": 2_500_000,
            "cachedReadTokens": 1_950_000,
            "cachedWriteTokens": 0,
            "outputTokens": 120_000,
            "thoughtTokens": 30_000,
            "totalTokens": 2_620_000,
        }
        rec_default = telemetry.reconcile_session_usage([t1, t2])
        rec_hyd = telemetry.reconcile_session_usage([t1, t2], model="gemini-4-hydrogen")
        rec_neon = telemetry.reconcile_session_usage([t1, t2], model="google-cloud/gemini-4-neon")

        self.assertTrue(rec_default["reconciliation_verified"])
        self.assertTrue(rec_hyd["reconciliation_verified"])
        self.assertTrue(rec_neon["reconciliation_verified"])
        self.assertEqual(rec_default["pricing_model"], "gemini-4-hydrogen")
        self.assertEqual(rec_neon["pricing_model"], "gemini-4-neon")
        self.assertAlmostEqual(
            rec_default["session_total_stage2_usd"],
            rec_hyd["session_total_stage2_usd"],
            places=12,
        )
        # Token counters remain identical across pricing models.
        for field in telemetry.COUNTERS:
            key = "session_total_tokens" if field == "total_tokens" else f"session_total_{field}"
            self.assertEqual(rec_neon[key], rec_hyd[key])

        # Expected Neon total: uncached=550,000 * $3 + cached=1,950,000 * $0.15 + output=120,000 * $15
        # = $1.65 + $0.2925 + $1.80 = $3.7425
        self.assertAlmostEqual(rec_neon["session_total_stage2_usd"], 3.7425, places=6)
        self.assertAlmostEqual(
            rec_neon["session_total_stage2_usd"],
            2.0 * rec_hyd["session_total_stage2_usd"],
            places=9,
        )
        # Turn-level sum invariant holds exactly.
        self.assertAlmostEqual(
            rec_neon["turn_1_delta_stage2_usd"] + rec_neon["turn_2_delta_stage2_usd"],
            rec_neon["session_total_stage2_usd"],
            places=12,
        )


class TestInfra3SanitizedDhdtArtifactsExtractor(unittest.TestCase):
    def test_extracts_satisfied_cited_and_strips_all_prose(self) -> None:
        raw_artifacts = {
            "satisfied": {
                "H01_check_alpha": True,
                "H02_check_beta": True,
                "H03_check_gamma": False,
                "S01_soft_delta": True,
                "A long sentence with confidential gated task prose that must never leak": True,
            },
            "cited": {
                "H01_check_alpha": True,
                "H02_check_beta": False,  # pure register forfeit
                "H03_check_gamma": True,
                "S01_soft_delta": False,  # pure register forfeit
                "A long sentence with confidential gated task prose that must never leak": True,
            },
            "objective": {
                "cost": 125000.0,
                "bound": 100000.0,
                "O": 0.8,
                "G": False,
                "A": False,
                "beats_bound": False,
                "debug_prose": "This sensitive verifier commentary must be completely stripped.",
            },
            "freeform_notes": "More gated text that must never appear in sanitized output.",
        }

        res = dhdt_ext.extract_dhdt_artifacts(raw_artifacts)
        self.assertTrue(res["available"])
        self.assertTrue(res["privacy_sanitized"])
        self.assertEqual(res["checks_total"], 5)
        self.assertEqual(res["checks_passed"], 2)
        self.assertEqual(res["physical_only_passed"], 4)
        self.assertEqual(res["register_forfeit_count"], 2)
        self.assertEqual(res["physical_fail_count"], 1)
        self.assertEqual(res["register_forfeit_check_ids"], ["H02_check_beta", "S01_soft_delta"])
        self.assertEqual(res["physical_fail_check_ids"], ["H03_check_gamma"])
        self.assertEqual(res["primary_failure_class"], "FC-4")
        self.assertEqual(res["hard_total"], 3)
        self.assertEqual(res["hard_passed"], 1)
        self.assertFalse(res["hard_gate_passed"])
        self.assertEqual(res["objective"]["cost"], 125000.0)
        self.assertNotIn("debug_prose", res["objective"])
        self.assertTrue(
            any(row["check_id"].startswith("id_sha256_") for row in res["per_check"])
        )

        dumped = json.dumps(res)
        self.assertNotIn("confidential", dumped)
        self.assertNotIn("sensitive verifier commentary", dumped)
        self.assertNotIn("freeform_notes", dumped)

    def test_pass_and_fc3_and_explicit_hard_ids(self) -> None:
        all_pass = {
            "satisfied": {"C01": True, "C02": True},
            "cited": {"C01": True, "C02": True},
            "hard_families": ["C01"],
        }
        res_pass = dhdt_ext.extract_dhdt_artifacts(all_pass)
        self.assertEqual(res_pass["primary_failure_class"], "PASS")
        self.assertEqual(res_pass["hard_total"], 1)
        self.assertEqual(res_pass["hard_passed"], 1)
        self.assertTrue(res_pass["hard_gate_passed"])

        phys_fail = {
            "satisfied": {"C01": False, "C02": False, "C03": True},
            "cited": {"C01": True, "C02": True, "C03": False},
        }
        res_fc3 = dhdt_ext.extract_dhdt_artifacts(phys_fail, hard_ids=["C01", "C02"])
        self.assertEqual(res_fc3["primary_failure_class"], "FC-3")
        self.assertEqual(res_fc3["physical_fail_count"], 2)
        self.assertEqual(res_fc3["register_forfeit_count"], 1)
        self.assertEqual(res_fc3["hard_total"], 2)
        self.assertEqual(res_fc3["hard_passed"], 0)
        self.assertFalse(res_fc3["hard_gate_passed"])

    def test_missing_or_malformed_artifacts_returns_fc6(self) -> None:
        for bad in (None, {}, {"satisfied": [], "cited": {}}, {"satisfied": {}, "cited": {}}):
            res = dhdt_ext.extract_dhdt_artifacts(bad)  # type: ignore[arg-type]
            self.assertFalse(res["available"])
            self.assertEqual(res["primary_failure_class"], "FC-6")
            self.assertEqual(res["per_check"], [])


if __name__ == "__main__":
    unittest.main()
