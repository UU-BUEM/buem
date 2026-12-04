"""Heating-limit rule and surface resistances in the Dutch envelope table."""
import copy

import numpy as np
import pandas as pd
import pytest

from buem.config.setback import NO_HEATING_LB_C, apply_heating_limit, heating_limit_mask


def _cfg_with_weather(T_values):
    idx = pd.date_range("2018-01-01", periods=len(T_values), freq="h")
    return {"weather": pd.DataFrame({"T": T_values}, index=idx), "comfortT_lb": 20.0}


def test_mask_selects_whole_days_above_limit():
    T = np.r_[np.full(24, 10.0), np.full(24, 16.0), np.r_[np.full(12, 20.0), np.full(12, 9.0)]]
    cfg = _cfg_with_weather(T)
    mask = heating_limit_mask(cfg["weather"]["T"], 15.0)
    # day 1 mean 10, day 2 mean 16, day 3 mean 14.5
    assert not mask[:24].any()
    assert mask[24:48].all()
    assert not mask[48:].any()


def test_apply_heating_limit_lifts_lower_bound_only_on_warm_days():
    T = np.r_[np.full(24, 10.0), np.full(24, 16.0)]
    cfg = apply_heating_limit({**_cfg_with_weather(T), "heating_limit_T": 15.0})
    lb = cfg["comfortT_lb"].to_numpy()
    assert (lb[:24] == 20.0).all()
    assert (lb[24:] == NO_HEATING_LB_C).all()


def test_apply_heating_limit_keeps_hourly_setback_schedule():
    T = np.r_[np.full(24, 10.0), np.full(24, 16.0)]
    cfg = _cfg_with_weather(T)
    cfg["comfortT_lb"] = pd.Series(np.tile([20.0, 16.0], 24), index=cfg["weather"].index)
    cfg["heating_limit_T"] = 15.0
    lb = apply_heating_limit(cfg)["comfortT_lb"].to_numpy()
    assert list(lb[:2]) == [20.0, 16.0]
    assert (lb[24:] == NO_HEATING_LB_C).all()


def test_no_op_without_limit():
    cfg = _cfg_with_weather(np.full(24, 20.0))
    assert apply_heating_limit(cfg)["comfortT_lb"] == 20.0


def test_model_delivers_no_heating_on_limited_days():
    from buem.config.cfg_attribute import cfg as DEFAULT_CFG
    from buem.thermal.model_buem import ModelBUEM

    cfg = copy.deepcopy(DEFAULT_CFG)
    cfg["comfortT_lb"], cfg["comfortT_ub"] = 20.0, 26.0
    cfg["heating_limit_T"] = 12.0
    cfg = apply_heating_limit(cfg)
    mask = heating_limit_mask(cfg["weather"]["T"], 12.0)
    m = ModelBUEM(cfg)
    m.sim_model(method="iso")
    assert mask.any()
    assert np.all(m.heating_load[mask] == 0.0)
    assert m.heating_load[~mask].sum() > 0.0


def test_nl_envelope_reference_includes_surface_resistances():
    """Every opaque U in the Dutch table equals 1/(R_si + R_c + R_se) for a
    construction resistance R_c of at least 0.15 m²K/W (the lowest
    Bouwbesluit-era value), so no entry can exceed that bound."""
    from importlib.resources import files

    from buem.buildings.mapping.tabula_helpers import OPAQUE_SURFACE_RESISTANCE

    path = files("buem").joinpath("data/reference/nl_envelope_reference.csv")
    with path.open(encoding="utf-8") as handle:
        table = pd.read_csv(handle, comment="#")
    for column, component in (("U_Wall", "Wall"), ("U_Roof", "Roof"), ("U_Floor", "Floor")):
        bound = 1.0 / (OPAQUE_SURFACE_RESISTANCE[component] + 0.15)
        assert (table[column] <= bound + 1e-3).all(), column
    pre_1965_th = table[(table["construction_year_class"] == "NL.01") & (table["building_type"] == "TH")]
    assert float(pre_1965_th["U_Floor"].iloc[0]) == pytest.approx(1.0 / (0.21 + 0.15), abs=1e-3)
