"""Public service facade for M4 toughness_floor_gate."""

from __future__ import annotations

from typing import Any, Sequence

from welding_rod_query.base_metal_norm import NormalizedBaseMetal
from welding_rod_query.core import ConfigHashMismatchError, compute_config_hash, load_project_json
from welding_rod_query.filler_alias_graph import FillerMetalSpec

from .contracts import (
    INSUFFICIENT_LOW_TEMP_EVIDENCE,
    EvidenceGapNotice,
    ToughnessGateResult,
    ToughnessPolicyProfile,
)
from .impact_guard import evaluate_filler_candidates


class ToughnessFloorGateService:
    """Enforces cryogenic Charpy KV2 floors and diffusible hydrogen limits."""

    def __init__(
        self,
        initial_config_hash: str | None = None,
        initial_version_tag: str | None = None,
    ) -> None:
        defaults: dict[str, Any] = load_project_json("configs/welding_defaults.json")
        policies: dict[str, Any] = load_project_json("configs/welding_policies.json")
        self._baseline_policy: dict[str, Any] = dict(policies.get("baseline_policy", {}))
        self._default_max_hydrogen = float(defaults.get("default_max_hydrogen_ml", 5.0))
        self._default_service_temp_c = int(defaults.get("default_service_temp_c", -20))

        version_tag = initial_version_tag or str(
            self._baseline_policy.get("version_tag", defaults.get("active_version", "base"))
        )
        config_hash = initial_config_hash or compute_config_hash(self._baseline_policy)
        self._profile = self._build_profile(
            policy_payload=self._baseline_policy,
            config_hash=config_hash,
            version_tag=version_tag,
        )

    def _build_profile(
        self,
        policy_payload: dict[str, Any],
        config_hash: str,
        version_tag: str,
    ) -> ToughnessPolicyProfile:
        merged_floors = dict(self._baseline_policy.get("temperature_c_floors", {}))
        merged_floors.update(policy_payload.get("temperature_c_floors", {}))
        temp_floors = {int(k): float(v) for k, v in merged_floors.items()}

        merged_h_caps = {
            int(k): float(v)
            for k, v in self._baseline_policy.get("hydrogen_caps_by_temp", {}).items()
        }
        merged_h_caps.update(
            {int(k): float(v) for k, v in policy_payload.get("hydrogen_caps_by_temp", {}).items()}
        )

        merged_overrides = dict(self._baseline_policy.get("grade_temp_overrides", {}))
        merged_overrides.update(policy_payload.get("grade_temp_overrides", {}))

        policy_default_temp = policy_payload.get("default_service_temp_c")
        default_service_temp_c = (
            int(policy_default_temp)
            if policy_default_temp is not None
            else self._default_service_temp_c
        )

        return ToughnessPolicyProfile(
            config_hash=config_hash,
            version_tag=version_tag,
            temperature_c_floors=temp_floors,
            grade_overrides=merged_overrides,
            strict_kv2_margin_joules=float(policy_payload.get("strict_kv2_margin_joules", 0.0)),
            strict_hydrogen_margin_ml=float(policy_payload.get("strict_hydrogen_margin_ml", 0.0)),
            default_max_hydrogen_ml=self._default_max_hydrogen,
            hydrogen_caps_by_temp=merged_h_caps,
            default_service_temp_c=default_service_temp_c,
        )

    @property
    def active_config_hash(self) -> str:
        """Return currently bound policy config_hash."""
        return self._profile.config_hash

    @property
    def active_profile(self) -> ToughnessPolicyProfile:
        """Return active toughness policy profile."""
        return self._profile

    @property
    def default_service_temp_c(self) -> int:
        """Return the version-level fallback service temperature (C)."""
        return self._profile.default_service_temp_c

    def invalidate_on_config_change(
        self,
        new_config_hash: str,
        version_tag: str,
        policy_payload: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        """Refresh KV2 and hydrogen thresholds when dictionary rollout state changes."""
        old_hash = self._profile.config_hash
        effective_payload = dict(policy_payload) if policy_payload is not None else dict(self._baseline_policy)
        self._profile = self._build_profile(
            policy_payload=effective_payload,
            config_hash=new_config_hash,
            version_tag=version_tag,
        )
        return {
            "module": "toughness_floor_gate",
            "old_config_hash": old_hash,
            "new_config_hash": new_config_hash,
            "version_tag": version_tag,
            "strict_kv2_margin_joules": self._profile.strict_kv2_margin_joules,
            "strict_hydrogen_margin_ml": self._profile.strict_hydrogen_margin_ml,
        }

    def evaluate(
        self,
        candidate_specs: Sequence[FillerMetalSpec],
        base_metal: NormalizedBaseMetal,
        service_temp_c: int,
        expected_config_hash: str | None = None,
    ) -> ToughnessGateResult:
        """Evaluate candidate filler specs against active KV2 and hydrogen thresholds."""
        if expected_config_hash is not None and expected_config_hash != self._profile.config_hash:
            raise ConfigHashMismatchError(
                expected_hash=expected_config_hash,
                actual_hash=self._profile.config_hash,
                module_name="toughness_floor_gate",
            )

        passed, blocked, req_kv2, max_h = evaluate_filler_candidates(
            specs=candidate_specs,
            profile=self._profile,
            base_metal=base_metal,
            service_temp_c=service_temp_c,
        )

        evidence_gaps = tuple(
            EvidenceGapNotice(
                filler_code=ticket.filler_code,
                service_temp_c=ticket.service_temp_c,
                measured_min_temp_c=(
                    ticket.measured_min_temp_c
                    if ticket.measured_min_temp_c is not None
                    else ticket.service_temp_c
                ),
                measured_max_temp_c=ticket.measured_max_temp_c,
                boundary_kv2_joules=ticket.actual_kv2_joules,
                reason_code=INSUFFICIENT_LOW_TEMP_EVIDENCE,
                message=ticket.message,
            )
            for ticket in blocked
            if INSUFFICIENT_LOW_TEMP_EVIDENCE in ticket.violation_codes
        )

        return ToughnessGateResult(
            config_hash=self._profile.config_hash,
            version_tag=self._profile.version_tag,
            canonical_grade=base_metal.canonical_grade,
            service_temp_c=service_temp_c,
            required_kv2_joules=req_kv2,
            max_hydrogen_ml=max_h,
            passed=tuple(passed),
            blocked_tickets=tuple(blocked),
            evidence_gaps=evidence_gaps,
        )
