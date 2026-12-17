"""Deterministic irrigation calculation.

This module deliberately contains no language-model calls. The model can explain
or request the calculation, but it cannot invent the volume or duration.
"""

from __future__ import annotations

from app.core.models import IrrigationPlan, RecentState, SiteProfile
from app.core.rules import RULES_VERSION


def plan_irrigation(
    profile: SiteProfile,
    state: RecentState,
    *,
    preventive: bool = False,
    fraction: float = 1.0,
    max_duration_override_min: float | None = None,
) -> IrrigationPlan:
    if state.latest_moisture is None:
        raise ValueError("latest_moisture is required")

    soil = profile.soil_or_substrate
    irrigation = profile.irrigation
    target = soil.target_lower_vwc
    if preventive and state.latest_moisture >= soil.target_lower_vwc:
        # Operator-requested preventive replenishment: when moisture is hovering in the lower half
        # of the FAO-56 target band (>= target_lower_vwc and < midpoint), safely restore to midpoint.
        midpoint = round(soil.target_lower_vwc + 0.5 * (soil.target_upper_vwc - soil.target_lower_vwc), 4)
        if state.latest_moisture < midpoint:
            target = midpoint
    fraction = max(0.2, min(1.0, float(fraction)))
    deficit = max(0.0, target - state.latest_moisture) * fraction

    # VWC deficit * root-zone depth gives water depth; convert m to mm.
    root_zone_mm = deficit * profile.crop.root_depth_m * 1000
    requested_volume = root_zone_mm * profile.engineering.area_m2 / irrigation.efficiency
    max_dur = irrigation.max_single_duration_min
    if max_duration_override_min is not None:
        max_dur = min(max_dur, max(1.0, float(max_duration_override_min)))
    max_vol_by_dur = max_dur * irrigation.total_flow_lph / 60.0
    approved_volume = min(requested_volume, irrigation.max_single_volume_l, max_vol_by_dur)
    duration = approved_volume / irrigation.total_flow_lph * 60
    capped = requested_volume > approved_volume

    if capped:
        # A cap is a safety boundary, not permission to silently schedule a second run.
        duration = min(duration, max_dur)

    return IrrigationPlan(
        profile_id=profile.profile_id,
        latest_moisture_vwc=state.latest_moisture,
        target_lower_vwc=soil.target_lower_vwc,
        deficit_vwc=deficit,
        calculated_root_zone_mm=root_zone_mm,
        requested_volume_l=round(requested_volume, 3),
        approved_volume_l=round(approved_volume, 3),
        duration_min=round(duration, 3),
        capped=capped,
        rules_version=RULES_VERSION,
    )
