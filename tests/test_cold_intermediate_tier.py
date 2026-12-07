"""Feature tests for the -35C cold-region intermediate tier rule.

Covers:
- linear interpolation of KV2 floors and diffusible-hydrogen ceilings between
  the active policy's -20C (warm) and -40C (cold) tiers;
- the evidence floor: service temperature below a filler's coldest measured
  point yields INSUFFICIENT_LOW_TEMP_EVIDENCE and stops the recommendation;
- versioned default service temperature resolution when no temperature is
  supplied (the catalog base-metal default no longer governs);
- margin hand-off into candidate ranking and end-to-end engine/HTTP output.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from welding_rod_query.base_metal_norm import BaseMetalNormService
from welding_rod_query.filler_alias_graph import FillerAliasGraphService, FillerMetalSpec
from welding_rod_query.filler_alias_graph.alias_rewriter import DirectedAliasEdge
from welding_rod_query.server import WeldingQueryEngine, create_server
from welding_rod_query.toughness_floor_gate import (
    INSUFFICIENT_LOW_TEMP_EVIDENCE,
    ToughnessFloorGateService,
    interpolate_tier_value,
    resolve_required_thresholds,
)


def make_evidence_limited_filler() -> FillerMetalSpec:
    """Affordable low-hydrogen electrode whose KV2 measurements stop at -20C."""
    return FillerMetalSpec(
        code="J507-PINGJIA",
        standard="GB/T 5117",
        process="SMAW",
        coating="basic_low_hydrogen",
        hydrogen_class="H5",
        hydrogen_rank=3,
        diffusible_hydrogen_ml=4.8,
        min_tensile_mpa=490,
        min_yield_mpa=400,
        impact_kv2_by_temp={"20": 130.0, "0": 105.0, "-20": 80.0},
        aliases=("平价寒带507",),
    )


class TestIntermediateTierThresholds(unittest.TestCase):
    """Threshold interpolation between two policy temperature tiers."""

    def setUp(self) -> None:
        self.metal_norm = BaseMetalNormService()
        self.graph = FillerAliasGraphService()
        self.gate = ToughnessFloorGateService()
        self.specs = {s.code: s for s in self.graph.list_specs()}

    def test_interpolate_helper_midpoint_exact_and_endpoint_clamp(self) -> None:
        points = {-20: 34.0, -40: 47.0}
        self.assertAlmostEqual(interpolate_tier_value(points, -35), 43.75, places=6)
        self.assertEqual(interpolate_tier_value(points, -20), 34.0)
        self.assertEqual(interpolate_tier_value(points, -40), 47.0)
        self.assertEqual(interpolate_tier_value(points, -60), 47.0)
        self.assertEqual(interpolate_tier_value(points, 0), 34.0)
        self.assertIsNone(interpolate_tier_value({}, -35))

    def test_minus35_q355d_uses_interpolated_kv2_and_hydrogen_not_warm_tier(self) -> None:
        metal = self.metal_norm.normalize("Q355D")
        required_kv2, max_hydrogen, require_low_h = resolve_required_thresholds(
            profile=self.gate.active_profile,
            base_metal=metal,
            service_temp_c=-35,
        )
        # KV2: 34 J at -20C -> 47 J at -40C, 75% toward the cold tier.
        self.assertAlmostEqual(required_kv2, 43.75, places=6)
        # Hydrogen: 5.0 -> 4.5 mL/100g over the same bracket.
        self.assertAlmostEqual(max_hydrogen, 4.625, places=6)
        self.assertTrue(require_low_h)
        self.assertEqual(self.gate.active_profile.hydrogen_caps_by_temp[-20], 5.0)
        self.assertEqual(self.gate.active_profile.hydrogen_caps_by_temp[-40], 4.5)

    def test_q355ne_grade_floor_and_grade_h_ceiling_dominate_at_minus35(self) -> None:
        metal = self.metal_norm.normalize("Q355NE")
        required_kv2, max_hydrogen, require_low_h = resolve_required_thresholds(
            profile=self.gate.active_profile,
            base_metal=metal,
            service_temp_c=-35,
        )
        # Grade override already guarantees the -40-tier KV2 floor (47 J) and
        # a 4.5 mL hydrogen ceiling; interpolation must not relax those.
        self.assertEqual(required_kv2, 47.0)
        self.assertEqual(max_hydrogen, 4.5)
        self.assertTrue(require_low_h)

    def test_exact_tier_temperatures_keep_legacy_threshold_values(self) -> None:
        q355d = self.metal_norm.normalize("Q355D")
        self.assertEqual(
            resolve_required_thresholds(self.gate.active_profile, q355d, -20),
            (34.0, 5.0, True),
        )
        self.assertEqual(
            resolve_required_thresholds(self.gate.active_profile, q355d, -50),
            (54.0, 4.5, True),
        )
        q355ne = self.metal_norm.normalize("Q355NE")
        self.assertEqual(
            resolve_required_thresholds(self.gate.active_profile, q355ne, -40),
            (47.0, 4.5, True),
        )
        q355b = self.metal_norm.normalize("Q355B")
        self.assertEqual(
            resolve_required_thresholds(self.gate.active_profile, q355b, 20),
            (34.0, 25.0, False),
        )


class TestMinus35CandidateScreening(unittest.TestCase):
    """Gate outcomes for the -35C cold-region query."""

    def setUp(self) -> None:
        self.metal_norm = BaseMetalNormService()
        self.graph = FillerAliasGraphService()
        self.gate = ToughnessFloorGateService()
        self.specs = {s.code: s for s in self.graph.list_specs()}
        self.q355d = self.metal_norm.normalize("Q355D")

    def test_affordable_e5015_j507_passes_interpolated_minus35_gate(self) -> None:
        result = self.gate.evaluate(
            candidate_specs=[self.specs["E5015"], self.specs["E4303"], self.specs["E71T-1C"]],
            base_metal=self.q355d,
            service_temp_c=-35,
        )
        self.assertEqual([p.filler_code for p in result.passed], ["E5015"])
        e5015 = result.passed[0]
        self.assertAlmostEqual(e5015.actual_kv2_joules, 56.5, places=6)
        self.assertAlmostEqual(e5015.required_kv2_joules, 43.75, places=6)
        # E5015 [H] = 4.6 sits just inside the interpolated 4.625 ceiling.
        self.assertGreater(e5015.hydrogen_margin_ml, 0.0)
        self.assertLess(e5015.hydrogen_margin_ml, 0.1)

        blocked = {t.filler_code: t for t in result.blocked_tickets}
        self.assertIn("E4303", blocked)
        self.assertIn("LOW_KV2_IMPACT_ENERGY", blocked["E4303"].violation_codes)
        self.assertIn("EXCESS_DIFFUSIBLE_HYDROGEN", blocked["E4303"].violation_codes)
        self.assertIn("NON_LOW_HYDROGEN_COATING", blocked["E4303"].violation_codes)
        self.assertIn("E71T-1C", blocked)

    def test_cold_tier_snap_at_minus40_would_reject_the_same_e5015(self) -> None:
        """Applying the -40 tier wholesale drops the affordable J507 on hydrogen."""
        cold_result = self.gate.evaluate(
            candidate_specs=[self.specs["E5015"]],
            base_metal=self.q355d,
            service_temp_c=-40,
        )
        self.assertEqual([p.filler_code for p in cold_result.passed], [])
        ticket = cold_result.blocked_tickets[0]
        self.assertEqual(ticket.filler_code, "E5015")
        self.assertIn("EXCESS_DIFFUSIBLE_HYDROGEN", ticket.violation_codes)
        self.assertAlmostEqual(ticket.max_hydrogen_ml, 4.5, places=6)
        self.assertGreater(ticket.hydrogen_excess_ml, 0.0)

    def test_arctic_canary_interpolated_thresholds_feed_new_margins(self) -> None:
        """The updated grayscale version tightens -35 thresholds and re-ranks."""
        with tempfile.TemporaryDirectory() as tmp:
            engine = WeldingQueryEngine(db_path=Path(tmp) / "cold.db")
            engine.rollout.publish_canary(expected_revision=1, canary_percent=25)
            result = engine.toughness_gate.evaluate(
                candidate_specs=[
                    self.specs["E5015"],
                    self.specs["E7018"],
                    self.specs["E7018-1"],
                    self.specs["J507RH"],
                    self.specs["E71T-9C-J"],
                    self.specs["E5515-G"],
                ],
                base_metal=self.q355d,
                service_temp_c=-35,
                expected_config_hash=engine.toughness_gate.active_config_hash,
            )
        self.assertAlmostEqual(result.required_kv2_joules, 54.5, places=6)
        self.assertAlmostEqual(result.max_hydrogen_ml, 4.125, places=6)
        self.assertEqual(
            [p.filler_code for p in result.passed],
            ["J507RH", "E7018-1", "E71T-9C-J"],
        )
        blocked_codes = {t.filler_code for t in result.blocked_tickets}
        self.assertEqual(blocked_codes, {"E5015", "E7018", "E5515-G"})
        # Margins handed to ranking are strictly descending for the passed set.
        ratios = [p.margin_ratio for p in result.passed]
        self.assertEqual(ratios, sorted(ratios, reverse=True))


class TestEvidenceFloor(unittest.TestCase):
    """Below the filler's measured lower limit => insufficient evidence, stop."""

    def setUp(self) -> None:
        self.metal_norm = BaseMetalNormService()
        self.gate = ToughnessFloorGateService()
        self.graph = FillerAliasGraphService()
        self.specs = {s.code: s for s in self.graph.list_specs()}
        self.q355d = self.metal_norm.normalize("Q355D")
        self.limited = make_evidence_limited_filler()

    def test_below_measured_minimum_emits_notice_and_stops_recommendation(self) -> None:
        result = self.gate.evaluate(
            candidate_specs=[self.limited, self.specs["E5015"]],
            base_metal=self.q355d,
            service_temp_c=-35,
        )
        self.assertEqual([p.filler_code for p in result.passed], ["E5015"])

        tickets = [t for t in result.blocked_tickets if t.filler_code == self.limited.code]
        self.assertEqual(len(tickets), 1)
        ticket = tickets[0]
        self.assertEqual(ticket.violation_codes, (INSUFFICIENT_LOW_TEMP_EVIDENCE,))
        self.assertEqual(ticket.measured_min_temp_c, -20)
        self.assertEqual(ticket.measured_max_temp_c, 20)
        self.assertIn("证据不足", ticket.message)
        self.assertIn("-35", ticket.message)

        self.assertEqual(len(result.evidence_gaps), 1)
        gap = result.evidence_gaps[0]
        self.assertEqual(gap.filler_code, self.limited.code)
        self.assertEqual(gap.reason_code, INSUFFICIENT_LOW_TEMP_EVIDENCE)
        self.assertEqual(gap.measured_min_temp_c, -20)
        self.assertIn("证据不足", gap.message)

        payload = result.to_dict()
        self.assertEqual(payload["evidence_gaps"][0]["filler_code"], self.limited.code)
        self.assertEqual(
            payload["insufficient_evidence"][0]["reason_code"],
            INSUFFICIENT_LOW_TEMP_EVIDENCE,
        )
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertIn(INSUFFICIENT_LOW_TEMP_EVIDENCE, serialized)
        self.assertIn("证据不足", serialized)

    def test_at_exact_measured_lower_bound_is_evaluated_normally(self) -> None:
        result = self.gate.evaluate(
            candidate_specs=[self.limited],
            base_metal=self.q355d,
            service_temp_c=-20,
        )
        self.assertEqual([p.filler_code for p in result.passed], [self.limited.code])
        self.assertEqual(result.evidence_gaps, ())
        self.assertEqual(result.blocked_tickets, ())

    def test_engine_excludes_evidence_limited_filler_from_recommendations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = WeldingQueryEngine(db_path=Path(tmp) / "evidence.db")
            graph = engine.alias_graph
            graph._specs[self.limited.code] = self.limited
            graph._alias_to_spec[self.limited.code] = self.limited
            graph._alias_to_spec["平价寒带507"] = self.limited
            graph._base_edges.append(
                DirectedAliasEdge(
                    source="J507",
                    target=self.limited.code,
                    weight=0.99,
                    relation="test_evidence_floor",
                )
            )
            graph._rebuild_condensed_graph()

            result = engine.process_query(
                raw_query="寒区-35℃ 结507 平价焊材",
                base_metal="Q355D",
                service_temp_c=-35,
            )

        graph_codes = [c["code"] for c in result["rewrite_graph"]["candidates"]]
        self.assertIn(self.limited.code, graph_codes)
        gap_codes = {g["filler_code"] for g in result["evidence_gaps"]}
        self.assertIn(self.limited.code, gap_codes)
        rec_codes = [item["code"] for item in result["final_recommendations"]]
        self.assertNotIn(self.limited.code, rec_codes)
        self.assertIn("E5015", rec_codes)
        self.assertTrue(
            any(
                t["filler_code"] == self.limited.code
                and INSUFFICIENT_LOW_TEMP_EVIDENCE in t["violation_codes"]
                for t in result["toughness_gate"]["blocked_tickets"]
            )
        )


class TestVersionedDefaultTemperature(unittest.TestCase):
    """Missing temperature resolves via the active grayscale policy version."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "default_temp.db"
        self.engine = WeldingQueryEngine(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_temp_uses_policy_grade_default_not_catalog_default(self) -> None:
        result = self.engine.process_query("Q355B现场焊选用什么焊条", base_metal="Q355B")
        # Catalog metadata still advertises the legacy +20C base-metal default,
        # but the engine must now use the active policy grade default (0C).
        self.assertEqual(result["base_metal"]["default_impact_temp_c"], 20)
        self.assertEqual(result["effective_service_temp_c"], 0)
        self.assertEqual(result["temp_default_source"], "active_policy_default")

    def test_query_text_temperature_is_preferred_over_policy_default(self) -> None:
        result = self.engine.process_query("寒区工程-35℃ Q355D选507", base_metal="Q355D")
        self.assertEqual(result["effective_service_temp_c"], -35)
        self.assertEqual(result["temp_default_source"], "query_text")

    def test_explicit_temperature_has_top_precedence(self) -> None:
        result = self.engine.process_query("Q355D选507", base_metal="Q355D", service_temp_c=-40)
        self.assertEqual(result["effective_service_temp_c"], -40)
        self.assertEqual(result["temp_default_source"], "request")

    def test_unknown_grade_falls_back_to_version_level_default(self) -> None:
        result = self.engine.process_query("未知钢号用507", base_metal="MysteryGrade-X1")
        self.assertFalse(result["base_metal"]["matched"])
        self.assertEqual(result["effective_service_temp_c"], -20)
        self.assertEqual(result["temp_default_source"], "active_policy_default")

    def test_canary_default_update_propagates_to_missing_temp_queries(self) -> None:
        self.engine.rollout.publish_canary(
            expected_revision=1,
            canary_percent=25,
            policy_overrides={
                "grade_temp_overrides": {
                    "Q355B": {
                        "default_temp_c": -35,
                        "min_kv2_joules": 34.0,
                        "max_hydrogen_ml": 5.0,
                        "require_low_hydrogen": True,
                    }
                }
            },
            reason="cold-region default temperature update",
        )
        result = self.engine.process_query("Q355B无温度字段查询", base_metal="Q355B")
        self.assertEqual(result["effective_service_temp_c"], -35)
        self.assertEqual(result["temp_default_source"], "active_policy_default")
        self.assertEqual(
            result["config_hash"],
            self.engine.rollout.active_state.config_hash,
        )


class TestMinus35EndToEndAndHttp(unittest.TestCase):
    """End-to-end -35 query ranking hand-off and live HTTP serialization."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e_cold.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_engine_minus35_recommends_affordable_filler_with_new_margins(self) -> None:
        engine = WeldingQueryEngine(db_path=self.db_path)
        result = engine.process_query(
            raw_query="寒区项目-35℃ Q355D 平价结507与E7018低氢",
            base_metal="Q355D",
            service_temp_c=-35,
        )
        self.assertEqual(result["effective_service_temp_c"], -35)
        rec_codes = [item["code"] for item in result["final_recommendations"]]
        self.assertIn("E5015", rec_codes)
        self.assertIn("E7018", rec_codes)

        e5015 = next(item for item in result["final_recommendations"] if item["code"] == "E5015")
        self.assertAlmostEqual(e5015["required_kv2_joules"], 43.75, delta=0.01)
        self.assertAlmostEqual(e5015["kv2_joules"], 56.5, places=2)
        self.assertAlmostEqual(e5015["kv2_margin_joules"], 12.75, places=2)
        self.assertGreater(e5015["margin_ratio"], 0.0)
        self.assertEqual(result["evidence_gaps"], [])

        gate_payload = result["toughness_gate"]
        self.assertAlmostEqual(gate_payload["required_kv2_joules"], 43.75, delta=0.01)
        passed_codes = [item["filler_code"] for item in gate_payload["passed"]]
        self.assertEqual(passed_codes, sorted(passed_codes, key=lambda c: -next(
            p["margin_ratio"] for p in gate_payload["passed"] if p["filler_code"] == c
        )))

    def test_live_http_query_minus35_returns_gate_and_evidence_surface(self) -> None:
        httpd, _ = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/welding/query",
                data=json.dumps(
                    {
                        "query": "寒区-35℃ Q355D 结507 7018",
                        "base_metal": "Q355D",
                        "service_temp_c": -35,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body["effective_service_temp_c"], -35)
            self.assertAlmostEqual(body["toughness_gate"]["required_kv2_joules"], 43.75, delta=0.01)
            self.assertIn("E5015", [r["code"] for r in body["final_recommendations"]])
            self.assertIn("evidence_gaps", body["toughness_gate"])
            self.assertEqual(body["toughness_gate"]["evidence_gaps"], [])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
