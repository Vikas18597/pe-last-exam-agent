"""Offline unit tests for Wave 18 non-behavioral infrastructure upgrades.

Covers:
  - Infra-1: Model-aware Stage-2 reference pricing table in ``tools/acp/telemetry.py``
  - Infra-3: Sanitized ``DHDT`` ``artifacts.json`` per-check extractor (prose-free)
"""

from __future__ import annotations

import hashlib
import json
import unittest

from tools.acp import dhdt_artifact_extractor as dhdt_ext
from tools.acp import telemetry


class TestInfra1ModelAwareStage2Pricing(unittest.TestCase):
    def test_neon_hydrogen_and_opus_stage2_rates_exact(self) -> None:
        """Check the published rates in docs/competition-notes.md section 5."""
        hydrogen = "gemini-4-hydrogen"
        neon = "gemini-4-neon"
        opus = "claude-opus-5.5"
        hydrogen_rates = {"uncached_input_per_m": 1.50, "cached_read_per_m": 0.075, "output_per_m": 7.50}
        neon_rates = {"uncached_input_per_m": 3.00, "cached_read_per_m": 0.15, "output_per_m": 15.00}
        opus_rates = {"uncached_input_per_m": 4.00, "cached_read_per_m": 0.20, "output_per_m": 20.00}
        self.assertEqual(telemetry.resolve_stage2_pricing(), (hydrogen, hydrogen_rates))
        self.assertEqual(telemetry.resolve_stage2_pricing(None), (hydrogen, hydrogen_rates))
        cases = (
            (hydrogen, (hydrogen, f"google-cloud/{hydrogen}"), hydrogen_rates),
            (neon, (neon, f"google-cloud/{neon}"), neon_rates),
            (
                opus,
                (opus, "claude-opus-5-5", f"google-cloud/{opus}", "google-cloud/claude-opus-5-5"),
                opus_rates,
            ),
        )
        for canonical, names, rates in cases:
            for name in names:
                with self.subTest(name=name):
                    resolved_id, resolved_rates = telemetry.resolve_stage2_pricing(name)
                    self.assertEqual((resolved_id, resolved_rates), (canonical, rates))
                    resolved_rates["output_per_m"] = -1.0
                    self.assertEqual(telemetry.STAGE2_PRICING_BY_MODEL[canonical], rates)
                    self.assertEqual(telemetry.resolve_stage2_pricing(name), (canonical, rates))
        _, default_rates = telemetry.resolve_stage2_pricing()
        default_rates["uncached_input_per_m"] = -1.0
        self.assertEqual(telemetry.resolve_stage2_pricing(), (hydrogen, hydrogen_rates))
        self.assertEqual(telemetry.resolve_stage2_pricing(None), (hydrogen, hydrogen_rates))

    def test_explicit_unsupported_model_never_gets_a_price(self) -> None:
        for model in (
            "", "   ", " gemini-4-hydrogen ", "GOOGLE-CLOUD/Gemini-4-Neon",
            "google-cloud/", "google-cloud/google-cloud/gemini-4-neon",
            "gemini-4-carbon", "google-cloud/gemini-4-argon",
            "CLAUDE-OPUS-5.5", " claude-opus-5-5 ", "google-cloud/google-cloud/claude-opus-5-5",
        ):
            with self.subTest(model=model):
                with self.assertRaisesRegex(ValueError, "Unsupported Stage-2 pricing model"):
                    telemetry.resolve_stage2_pricing(model)
                with self.assertRaisesRegex(ValueError, "Unsupported Stage-2 pricing model"):
                    telemetry.reconcile_session_usage([], model=model)

    def test_reconciliation_prices_single_token_deltas_without_changing_tokens(self) -> None:
        t1 = {
            "inputTokens": 1,
            "cachedReadTokens": 0,
            "cachedWriteTokens": 0,
            "outputTokens": 0,
            "thoughtTokens": 0,
            "totalTokens": 1,
        }
        t2 = {**t1, "inputTokens": 2, "cachedReadTokens": 1, "totalTokens": 2}
        t3 = {**t2, "outputTokens": 1, "totalTokens": 3}
        payloads = [t1, t2, t3]
        rec_default = telemetry.reconcile_session_usage(payloads)
        rec_hyd = telemetry.reconcile_session_usage(payloads, model="gemini-4-hydrogen")
        rec_neon = telemetry.reconcile_session_usage(payloads, model="google-cloud/gemini-4-neon")
        rec_opus = telemetry.reconcile_session_usage(payloads, model="claude-opus-5.5")
        rec_opus_alias = telemetry.reconcile_session_usage(payloads, model="google-cloud/claude-opus-5-5")

        self.assertTrue(rec_default["reconciliation_verified"])
        self.assertTrue(rec_neon["reconciliation_verified"])
        self.assertTrue(rec_opus["reconciliation_verified"])
        self.assertEqual(rec_default["usage_accounting_mode"], "cumulative")
        self.assertEqual(rec_default["pricing_model"], "gemini-4-hydrogen")
        self.assertEqual(rec_neon["pricing_model"], "gemini-4-neon")
        self.assertEqual(rec_opus["pricing_model"], "claude-opus-5.5")
        self.assertEqual(rec_default, rec_hyd)
        self.assertEqual(rec_opus, rec_opus_alias)
        for rec in (rec_neon, rec_opus):
            for field in telemetry.COUNTERS:
                key = "session_total_tokens" if field == "total_tokens" else f"session_total_{field}"
                self.assertEqual(rec[key], rec_hyd[key])
                for model_turn, hydrogen_turn in zip(rec["turns"], rec_hyd["turns"]):
                    self.assertEqual(model_turn[f"delta_{field}"], hydrogen_turn[f"delta_{field}"])

        for rec, turn_costs, total in (
            (rec_hyd, (0.0000015, 0.000000075, 0.00000750), 0.000009075),
            (rec_neon, (0.000003, 0.00000015, 0.000015), 0.00001815),
            (rec_opus, (0.000004, 0.00000020, 0.000020), 0.00002420),
        ):
            with self.subTest(model=rec["pricing_model"]):
                for i, usd in enumerate(turn_costs, start=1):
                    self.assertAlmostEqual(rec["turns"][i - 1]["delta_stage2_usd"], usd, places=18)
                    self.assertAlmostEqual(rec[f"turn_{i}_delta_stage2_usd"], usd, places=18)
                self.assertAlmostEqual(rec["session_total_stage2_usd"], total, places=18)


class TestInfra3SanitizedDhdtArtifactsExtractor(unittest.TestCase):
    def test_extracts_only_per_check_statuses(self) -> None:
        res = dhdt_ext.extract_dhdt_artifacts({
            "satisfied": {"H01": True, "H02": True, "C03": False},
            "cited": {"H01": True, "H02": False, "C03": True},
            "hard_families": ["H02"],
            "objective": {"bound": 456.0, "G": True},
            "freeform_notes": "Synthetic verifier commentary.",
        })
        self.assertTrue(res["available"])
        self.assertTrue(res["privacy_sanitized"])
        self.assertEqual(set(res), {"schema_version", "available", "reason", "privacy_sanitized", "per_check"})
        self.assertEqual(
            res["per_check"],
            [
                {"check_id": "C03", "physical_pass": False, "registered": True,
                 "engineered_pass": False, "register_forfeit": False},
                {"check_id": "H01", "physical_pass": True, "registered": True,
                 "engineered_pass": True, "register_forfeit": False},
                {"check_id": "H02", "physical_pass": True, "registered": False,
                 "engineered_pass": False, "register_forfeit": True},
            ],
        )
        self.assertNotIn("Synthetic verifier commentary.", json.dumps(res))

    def test_hashes_original_invalid_key_bytes_without_leaking_prose(self) -> None:
        """Use SHA-256 of exact UTF-8 byte fixtures, not normalized key text."""
        prose = "Synthetic caf\u00e9 check"
        max_id = "az.A_0-" + "x" * 41
        res = dhdt_ext.extract_dhdt_artifacts({
            "satisfied": {"C01": False, " C01\n": True, prose: False, max_id: True, max_id + "x": True},
            "cited": {"C01": True, " C01\n": False, prose: True, "": True},
        })
        self.assertTrue(res["available"])
        self.assertEqual(len(res["per_check"]), 6)
        self.assertEqual(
            {row["check_id"]: (row["physical_pass"], row["registered"]) for row in res["per_check"]},
            {
                "C01": (False, True),
                max_id: (True, False),
                "id_sha256_" + hashlib.sha256(b"az.A_0-" + b"x" * 42).hexdigest(): (True, False),
                "id_sha256_" + hashlib.sha256(b" C01\n").hexdigest(): (True, False),
                "id_sha256_" + hashlib.sha256(b"Synthetic caf\xc3\xa9 check").hexdigest(): (False, True),
                "id_sha256_" + hashlib.sha256(b"").hexdigest(): (False, True),
            },
        )
        self.assertNotIn(json.dumps(prose)[1:-1], json.dumps(res))

    def test_literal_fallback_spelling_does_not_join_distinct_checks(self) -> None:
        digest = hashlib.sha256(b"check A").hexdigest()
        hashed = f"id_sha256_{digest}"
        short_literal = f"id_sha256_{digest[:10]}"
        for literal, expected_id in (
            (short_literal, short_literal),
            (hashed, "id_sha256_" + hashlib.sha256(hashed.encode("ascii")).hexdigest()),
        ):
            with self.subTest(literal=literal):
                res = dhdt_ext.extract_dhdt_artifacts({
                    "satisfied": {"check A": True},
                    "cited": {literal: True},
                })
                self.assertTrue(res["available"])
                self.assertEqual(len(res["per_check"]), 2)
                self.assertEqual(
                    {row["check_id"]: (row["physical_pass"], row["registered"]) for row in res["per_check"]},
                    {hashed: (True, False), expected_id: (False, True)},
                )
                self.assertFalse(any(row["engineered_pass"] for row in res["per_check"]))

    def test_rejects_non_boolean_status_in_either_map(self) -> None:
        for field in ("satisfied", "cited"):
            for value in ("false", 1, None):
                with self.subTest(field=field, value=value):
                    artifacts: dict[str, dict[str, object]] = {
                        "satisfied": {"C01": True}, "cited": {"C01": True},
                    }
                    artifacts[field]["C01"] = value
                    res = dhdt_ext.extract_dhdt_artifacts(artifacts)
                    self.assertFalse(res["available"])
                    self.assertEqual(res["reason"], "invalid_check_entry")
                    self.assertEqual(res["per_check"], [])

    def test_missing_or_malformed_artifacts_have_no_check_rows(self) -> None:
        for bad, reason in (
            (None, "artifacts_missing"),
            ({}, "satisfied_or_cited_missing"),
            ({"satisfied": [], "cited": {}}, "satisfied_or_cited_missing"),
            ({"satisfied": {}, "cited": {}}, "empty_check_maps"),
            ({"satisfied": {"\ud800": True}, "cited": {}}, "invalid_check_entry"),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(dhdt_ext.extract_dhdt_artifacts(bad), {
                    "schema_version": "dhdt-sanitized-artifacts-1.0.0",
                    "available": False,
                    "reason": reason,
                    "privacy_sanitized": True,
                    "per_check": [],
                })


if __name__ == "__main__":
    unittest.main()
