"""Occupancy-driven heating setpoint setback -- ISO 13790 section 13
intermittency, for the hourly method.

The standard handles intermittent heating two ways depending on the
calculation method. A monthly or seasonal method cannot see the hours, so
it applies a reduction factor (ISO 13790 section 13.2.2; TABULA's
``F_red_htr1`` is such a factor, and buem uses it only in its
degree-day comparison estimator for exactly that reason). An **hourly**
method, which buem's 5R1C solve is, takes intermittency into account
directly by varying the setpoint hour by hour (section 13.2.1). Applying
a reduction factor on top of hour-varying setpoints would count the same
effect twice.

``ModelBUEM`` already accepts ``comfortT_lb``/``comfortT_ub`` as an
hourly series rather than a scalar, so nothing in the solver needs to
change; this module only builds the series.

On by default
-------------
The default comfort bounds are the EN 16798-1 category II residential
values (20 degC heating, 26 degC cooling, operative temperature). A
dwelling is not held at 20 degC while everyone sleeps or is out, so the
default profile ``night_and_away`` lowers the heating set-point in those
hours in proportion to the share of occupants asleep or away. Set
``setback_profile`` to ``"none"`` for a constant set-point.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from buem.config.reference_values import SetbackProfile, resolve_setback_profile

logger = logging.getLogger(__name__)


def build_setback_setpoints(
    base_lb: float,
    occ_nothome: pd.Series,
    occ_sleeping: pd.Series,
    profile: SetbackProfile,
) -> pd.Series:
    """Hourly heating setpoint under one setback profile.

    ``occ_nothome`` and ``occ_sleeping`` are *fractions* of occupants, not
    flags, so the reduction scales smoothly with how much of the household
    is away or asleep rather than switching at a threshold. Their sum is
    not guaranteed to stay within one, which is why the combined reduction
    is capped by ``max_setback_k`` before ``min_setpoint_c`` applies as an
    absolute floor.

    Returns an hourly series suitable for ``cfg["comfortT_lb"]``.
    """
    away = occ_nothome.astype(float).clip(lower=0.0, upper=1.0)
    asleep = occ_sleeping.astype(float).clip(lower=0.0, upper=1.0)

    reduction = (
        away * profile.away_setback_k + asleep * profile.asleep_setback_k
    ).clip(upper=profile.max_setback_k)

    setpoints = (base_lb - reduction).clip(lower=profile.min_setpoint_c)
    return setpoints.rename("comfortT_lb")


def apply_setback(cfg: dict) -> dict:
    """Replace ``cfg["comfortT_lb"]`` with an hourly setback series when
    ``cfg["setback_profile"]`` names one. Mutates and returns ``cfg``.

    A no-op unless a profile is named -- see the module docstring for why
    that is the default. Also a no-op, with a warning, when the occupancy
    presence signals are missing: a setback that silently did nothing
    would make a scenario run look like it had been applied.

    An ``comfortT_lb`` that is already an hourly series is a schedule the
    caller supplied; it takes precedence and is left unchanged.
    """
    profile = resolve_setback_profile(cfg.get("setback_profile"))
    if profile is None:
        return cfg

    base_lb = cfg.get("comfortT_lb")
    if isinstance(base_lb, pd.Series | np.ndarray):
        logger.info(
            "comfortT_lb is already an hourly schedule; setback_profile %r is not applied.",
            profile.profile_name,
        )
        return cfg
    if base_lb is None:
        raise ValueError("setback_profile requires comfortT_lb to be set.")

    occ_nothome = cfg.get("occ_nothome")
    occ_sleeping = cfg.get("occ_sleeping")
    if not isinstance(occ_nothome, pd.Series) or not isinstance(occ_sleeping, pd.Series):
        logger.warning(
            "setback_profile=%r was requested but occ_nothome/occ_sleeping are "
            "not available, so no setback was applied. The result is a "
            "constant-setpoint run despite the profile being named.",
            profile.profile_name,
        )
        return cfg

    setpoints = build_setback_setpoints(
        float(base_lb), occ_nothome, occ_sleeping, profile,
    )
    cfg["comfortT_lb"] = setpoints
    logger.info(
        "Applied setback profile %r: comfortT_lb %.1f -> %.1f..%.1f degC "
        "(mean %.2f)", profile.profile_name, float(base_lb),
        float(setpoints.min()), float(setpoints.max()), float(setpoints.mean()),
    )
    return cfg


#: Lower comfort bound on days above the heating limit: frost protection
#: only. A day warm enough to pass the limit never brings a dwelling near
#: it, so in effect no heating is delivered.
NO_HEATING_LB_C = 5.0


def heating_limit_mask(T_e: pd.Series, limit_c: float) -> np.ndarray:
    """Hours of the calendar days whose mean outdoor temperature exceeds
    ``limit_c`` (the heating-limit temperature, German *Heizgrenztemperatur*)."""
    daily_mean = T_e.groupby(T_e.index.normalize()).transform("mean")
    return (daily_mean > limit_c).to_numpy()


def apply_heating_limit(cfg: dict) -> dict:
    """Switch heating off on warm days when ``cfg["heating_limit_T"]`` is set.

    On every calendar day whose mean outdoor temperature exceeds the limit,
    the lower comfort bound is replaced by the frost-protection floor
    :data:`NO_HEATING_LB_C`, so the building floats or is cooled but is not
    heated, as with a heating system switched off outside the heating season. The upper bound is
    unchanged. Composes with a setback schedule, which is applied first.
    A no-op when the attribute is ``None`` (the default).
    """
    limit = cfg.get("heating_limit_T")
    if limit is None:
        return cfg
    weather = cfg.get("weather")
    if not isinstance(weather, pd.DataFrame) or "T" not in weather:
        raise ValueError("heating_limit_T requires cfg['weather'] with an outdoor temperature column 'T'.")
    T_e = weather["T"]
    lb = cfg.get("comfortT_lb")
    if lb is None:
        raise ValueError("heating_limit_T requires comfortT_lb to be set.")
    values = np.broadcast_to(np.asarray(lb, dtype=float), (len(T_e),)).copy()
    mask = heating_limit_mask(T_e, float(limit))
    values[mask] = NO_HEATING_LB_C
    cfg["comfortT_lb"] = pd.Series(values, index=T_e.index, name="comfortT_lb")
    logger.info("Applied heating limit %.1f degC: no heating on %d of %d days",
                float(limit), int(mask.sum()) // 24, len(T_e) // 24)
    return cfg


__all__ = ["NO_HEATING_LB_C", "apply_heating_limit", "apply_setback", "build_setback_setpoints",
           "heating_limit_mask"]
