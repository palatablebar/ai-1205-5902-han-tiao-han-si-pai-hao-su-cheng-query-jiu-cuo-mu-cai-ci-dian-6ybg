"""Impact energy interpolation and hydrogen ceiling verification logic."""

from __future__ import annotations

import hashlib
from typing import Iterable, Mapping

from welding_rod_query.base_metal_norm import NormalizedBaseMetal
from welding_rod_query.filler_alias_graph import FillerMetalSpec

from .contracts import (
    INSUFFICIENT_LOW_TEMP_EVIDENCE,
    PassedFillerEvaluation,
    ToughnessBlockTicket,
    ToughnessPolicyProfile,
)

#: Cryogenic hydrogen tier anchors used when a policy version does not ship an
#: explicit ``hydrogen_caps_by_temp`` ladder. The -20C/-40C pair is the warm and
#: cold bracket for the intermediate cold-region service temperatures (e.g. -35C).
DEFAULT_HYDROGEN_TIER_CAPS: Mapping[int, float] = {-20: 5.0, -40: 4.5}


def interpolate_tier_value(
    points: Mapping[int, float],
    temp_c: int | float,
) -> float | None:
    """Linearly interpolate a policy tier value at an interior temperature.

    Exact tier keys return the configured value unchanged. Temperatures outside
    the configured range clamp to the nearest endpoint tier, matching the
    step-function behaviour used for the outermost floors.
    """
    ordered = sorted((int(t_key), float(value)) for t_key, value in points.items())
    if not ordered:
        return None
    temp = float(temp_c)
    if temp <= ordered[0][0]:
        return ordered[0][1]
    if temp >= ordered[-1][0]:
        return ordered[-1][1]
    for idx in range(len(ordered) - 1):
        t0, v0 = ordered[idx]
        t1, v1 = ordered[idx + 1]
        if t0 <= temp <= t1:
            ratio = (temp - t0) / float(t1 - t0)
            return v0 + ratio * (v1 - v0)
    return ordered[-1][1]


def resolve_temperature_hydrogen_cap(
    profile: ToughnessPolicyProfile,
    service_temp_c: int,
) -> float | None:
    """Resolve the temperature-bracket diffusible hydrogen ceiling.

    Interior temperatures between two configured cryogenic tiers (for example
    -35C between -20C and -40C) receive the linearly interpolated ceiling, so
    the warm-tier cap is never reused for a colder intermediate service point.
    Temperatures warmer than the warmest cryogenic anchor impose no extra
    temperature tightening (the grade/default ceiling governs).
    """
    curve = profile.hydrogen_caps_by_temp or DEFAULT_HYDROGEN_TIER_CAPS
    ordered = sorted((int(t_key), float(value)) for t_key, value in curve.items())
    if not ordered:
        return None
    warmest_temp = ordered[-1][0]
    if service_temp_c > warmest_temp:
        return None
    return interpolate_tier_value(dict(ordered), service_temp_c)


def resolve_required_thresholds(
    profile: ToughnessPolicyProfile,
    base_metal: NormalizedBaseMetal,
    service_temp_c: int,
) -> tuple[float, float, bool]:
    """Compute effective KV2 floor (J), max diffusible [H] (mL/100g), and low-H flag.

    For service temperatures falling between two policy tiers both the KV2 floor
    and the hydrogen ceiling are linearly interpolated between the bracketing
    tiers of the *active policy version*; the warm-tier values are not carried
    over to intermediate cold temperatures.
    """
    base_temp_floor = interpolate_tier_value(profile.temperature_c_floors, service_temp_c)
    if base_temp_floor is None:
        base_temp_floor = 34.0

    grade_rule = profile.grade_overrides.get(base_metal.canonical_grade, {})
    grade_kv2 = float(grade_rule.get("min_kv2_joules", 27.0))
    required_kv2 = max(base_temp_floor, grade_kv2) + profile.strict_kv2_margin_joules

    raw_h_cap = float(grade_rule.get("max_hydrogen_ml", profile.default_max_hydrogen_ml))
    temp_h_cap = resolve_temperature_hydrogen_cap(profile, service_temp_c)
    if temp_h_cap is not None:
        raw_h_cap = min(raw_h_cap, temp_h_cap)
    max_hydrogen = max(2.0, raw_h_cap - profile.strict_hydrogen_margin_ml)

    require_low_h = bool(grade_rule.get("require_low_hydrogen", service_temp_c <= -20))
    return required_kv2, max_hydrogen, require_low_h


def _evidence_gap_ticket(
    spec: FillerMetalSpec,
    profile: ToughnessPolicyProfile,
    base_metal: NormalizedBaseMetal,
    service_temp_c: int,
    required_kv2: float,
    max_hydrogen: float,
    measured_min: int,
    measured_max: int | None,
) -> ToughnessBlockTicket:
    """Build the stop-recommendation ticket for a filler below its measured limit."""
    boundary_kv2 = float(spec.impact_kv2_by_temp.get(str(measured_min), 0.0))
    message = (
        f"证据不足：服务温度 {service_temp_c}℃ 低于焊材 {spec.code} 的实测冲击温度下限 "
        f"{measured_min}℃（实测温度点 {sorted(int(k) for k in spec.impact_kv2_by_temp)}℃），"
        "该温度区间没有实测 KV2 数据，不能依靠插值或外推放行，停止推荐该焊材。"
    )
    digest = hashlib.sha256(
        f"{profile.config_hash}:{base_metal.canonical_grade}:{service_temp_c}:{spec.code}:"
        f"{INSUFFICIENT_LOW_TEMP_EVIDENCE}".encode("utf-8")
    ).hexdigest()[:8]
    return ToughnessBlockTicket(
        ticket_id=f"BLK-{digest.upper()}",
        filler_code=spec.code,
        canonical_grade=base_metal.canonical_grade,
        service_temp_c=service_temp_c,
        actual_kv2_joules=boundary_kv2,
        required_kv2_joules=required_kv2,
        kv2_shortfall_joules=max(0.0, required_kv2 - boundary_kv2),
        actual_hydrogen_ml=float(spec.diffusible_hydrogen_ml),
        max_hydrogen_ml=max_hydrogen,
        hydrogen_excess_ml=0.0,
        violation_codes=(INSUFFICIENT_LOW_TEMP_EVIDENCE,),
        config_hash=profile.config_hash,
        version_tag=profile.version_tag,
        message=message,
        measured_min_temp_c=measured_min,
        measured_max_temp_c=measured_max,
    )


def evaluate_filler_candidates(
    specs: Iterable[FillerMetalSpec],
    profile: ToughnessPolicyProfile,
    base_metal: NormalizedBaseMetal,
    service_temp_c: int,
) -> tuple[list[PassedFillerEvaluation], list[ToughnessBlockTicket], float, float]:
    """Screen each candidate filler metal and emit block tickets for non-compliant items."""
    required_kv2, max_hydrogen, require_low_h = resolve_required_thresholds(
        profile=profile,
        base_metal=base_metal,
        service_temp_c=service_temp_c,
    )

    passed: list[PassedFillerEvaluation] = []
    blocked: list[ToughnessBlockTicket] = []

    for spec in specs:
        measured_min, measured_max = spec.measured_kv2_temp_bounds()

        # Evidence boundary first: colder than the filler's coldest measured point
        # means interpolation/extrapolation cannot support a recommendation.
        if measured_min is not None and service_temp_c < measured_min:
            blocked.append(
                _evidence_gap_ticket(
                    spec=spec,
                    profile=profile,
                    base_metal=base_metal,
                    service_temp_c=service_temp_c,
                    required_kv2=required_kv2,
                    max_hydrogen=max_hydrogen,
                    measured_min=measured_min,
                    measured_max=measured_max,
                )
            )
            continue

        actual_kv2 = spec.kv2_at_temp(service_temp_c)
        actual_h = float(spec.diffusible_hydrogen_ml)
        violations: list[str] = []

        kv2_shortfall = max(0.0, required_kv2 - actual_kv2)
        if kv2_shortfall > 1e-9:
            violations.append("LOW_KV2_IMPACT_ENERGY")

        h_excess = max(0.0, actual_h - max_hydrogen)
        if h_excess > 1e-9:
            violations.append("EXCESS_DIFFUSIBLE_HYDROGEN")

        if require_low_h and spec.hydrogen_rank == 0:
            violations.append("NON_LOW_HYDROGEN_COATING")

        if base_metal.matched and spec.min_yield_mpa < base_metal.yield_mpa - 25:
            violations.append("UNDERMATCHED_YIELD_STRENGTH")

        if violations:
            digest = hashlib.sha256(
                f"{profile.config_hash}:{base_metal.canonical_grade}:{service_temp_c}:{spec.code}".encode("utf-8")
            ).hexdigest()[:8]
            blocked.append(
                ToughnessBlockTicket(
                    ticket_id=f"BLK-{digest.upper()}",
                    filler_code=spec.code,
                    canonical_grade=base_metal.canonical_grade,
                    service_temp_c=service_temp_c,
                    actual_kv2_joules=actual_kv2,
                    required_kv2_joules=required_kv2,
                    kv2_shortfall_joules=kv2_shortfall,
                    actual_hydrogen_ml=actual_h,
                    max_hydrogen_ml=max_hydrogen,
                    hydrogen_excess_ml=h_excess,
                    violation_codes=tuple(violations),
                    config_hash=profile.config_hash,
                    version_tag=profile.version_tag,
                )
            )
            continue

        kv2_margin = actual_kv2 - required_kv2
        h_margin = max_hydrogen - actual_h
        margin_ratio = min(
            2.0,
            (kv2_margin / max(1.0, required_kv2)) + (h_margin / max(1.0, max_hydrogen)),
        )
        passed.append(
            PassedFillerEvaluation(
                filler_code=spec.code,
                actual_kv2_joules=actual_kv2,
                required_kv2_joules=required_kv2,
                kv2_margin_joules=kv2_margin,
                actual_hydrogen_ml=actual_h,
                max_hydrogen_ml=max_hydrogen,
                hydrogen_margin_ml=h_margin,
                margin_ratio=margin_ratio,
            )
        )

    passed.sort(key=lambda item: (-item.margin_ratio, item.filler_code))
    return passed, blocked, required_kv2, max_hydrogen
