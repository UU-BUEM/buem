"""ModelBUEM options of the ISO 13790 network: the MILP formulation, the
available heating/cooling power (Annex C.4.3) and the thermal-bridge
surcharge."""
from __future__ import annotations

import copy

import cvxpy as cp
import numpy as np
import pandas as pd
import pytest

from buem.analysis.tabula_method import (
    SeasonalClimate,
    seasonal_heating_need,
    transmission_conductance,
)
from buem.config.cfg_attribute import cfg as DEFAULT_CFG
from buem.thermal.model_buem import ModelBUEM

HOURS = 24 * 14  # two January weeks keep the MILP fast

MILP_SOLVERS = {"HIGHS", "GUROBI", "CBC", "GLPK_MI", "SCIP"}


def _cfg(**overrides) -> dict:
    cfg = copy.deepcopy(DEFAULT_CFG)
    idx = cfg["weather"].index[:HOURS]
    cfg["weather"] = cfg["weather"].loc[idx]
    for key in ("Q_ig", "elecLoad", "occ_nothome", "occ_sleeping"):
        cfg[key] = cfg[key].iloc[:HOURS]
    cfg.update(overrides)
    return cfg


def _run(method: str = "iso", **overrides) -> ModelBUEM:
    model = ModelBUEM(_cfg(**overrides))
    model.sim_model(method=method)
    return model


def _setback() -> pd.Series:
    idx = DEFAULT_CFG["weather"].index[:HOURS]
    return pd.Series(np.where(idx.hour < 6, 16.0, 20.0), index=idx)


# -- MILP -------------------------------------------------------------------

@pytest.mark.skipif(not MILP_SOLVERS & set(cp.installed_solvers()), reason="no MILP solver for cvxpy")
@pytest.mark.parametrize("control", ["air", "operative"])
def test_milp_matches_lp(control):
    """The MILP shares the LP's network equations; with a dead band the
    binaries change nothing, so the loads are the LP's."""
    kw = {"comfort_control": control, "comfortT_lb": _setback(), "comfortT_ub": 26.0, "mass_scheme": "cn"}
    lp = _run("lp", **kw)
    milp = _run("milp", **kw)
    np.testing.assert_allclose(milp.Q_HC, lp.Q_HC, atol=1e-4)
    np.testing.assert_allclose(milp.T_air, lp.T_air, atol=1e-4)
    assert np.all(milp.heating_load * milp.cooling_load == 0)


# -- available power ----------------------------------------------------------

def test_heating_power_limit_caps_load_and_lets_temperature_drop():
    free = _run(comfortT_lb=_setback(), comfortT_ub=26.0)
    limit = 0.6 * free.heating_load.max()
    capped = _run(comfortT_lb=_setback(), comfortT_ub=26.0, max_heating_power=limit)
    assert capped.heating_load.max() <= limit + 1e-9
    w = 0.3  # default comfort_control is operative
    t_ctrl = w * capped.T_air + (1 - w) * capped.T_sur
    lb = _setback().to_numpy()
    assert (t_ctrl < lb - 1e-3).any()
    # Hours below the band are exactly the hours running at the limit.
    under = t_ctrl < lb - 1e-6
    np.testing.assert_allclose(capped.heating_load[under], limit, rtol=1e-9)
    assert capped.heating_load.sum() < free.heating_load.sum()


def test_design_heating_power_uses_design_heat_load():
    model = ModelBUEM(_cfg(max_heating_power="design", design_T_min=-10.0))
    model.sim_model(method="iso")
    assert model.heating_load.max() <= model.calcDesignHeatLoad() + 1e-9


def test_unlimited_power_is_the_default():
    assert ModelBUEM(_cfg())._power_limits() == (None, None)


@pytest.mark.parametrize("method", ["lp", "milp"])
def test_power_limits_only_in_direct_solve(method):
    with pytest.raises(ValueError, match="direct"):
        _run(method, max_heating_power=1.0)


def test_invalid_power_limit_rejected():
    with pytest.raises(ValueError):
        _run(max_heating_power="peak")
    with pytest.raises(ValueError):
        _run(max_cooling_power=-1.0)


# -- thermal bridges -----------------------------------------------------------

def test_thermal_bridge_conductance_is_du_times_weighted_area():
    du = 0.1
    model = ModelBUEM(_cfg(delta_U_tb=du))
    model._initEnvelop()
    comps = model.cfg["components"]
    b_area = sum(
        float(e["area"]) * float(e.get("b_transmission", comp.get("b_transmission", 1.0)))
        for name, comp in comps.items() if name != "Ventilation"
        for e in comp.get("elements", [])
    )
    assert model.bH["ThermalBridges"]["Original"] == pytest.approx(du * b_area / 1000.0)


def test_thermal_bridges_raise_heating_and_design_load():
    base = _run()
    bridged = _run(delta_U_tb=0.1)
    assert bridged.heating_load.sum() > base.heating_load.sum()
    assert bridged.calcDesignHeatLoad() > base.calcDesignHeatLoad()


def test_no_thermal_bridges_by_default():
    model = ModelBUEM(_cfg())
    model._initEnvelop()
    assert "ThermalBridges" not in model.bH


def test_negative_thermal_bridge_surcharge_rejected():
    with pytest.raises(ValueError, match="delta_U_tb"):
        ModelBUEM(_cfg(delta_U_tb=-0.05))._initEnvelop()


def test_tabula_method_reads_the_same_surcharge():
    """The seasonal comparison adds the same dU * sum(b A) as the model."""
    cfg = _cfg(delta_U_tb=0.1)
    model = ModelBUEM(copy.deepcopy(cfg))
    model._initEnvelop()
    climate = SeasonalClimate(heating_days=200.0, theta_e=5.0,
                              i_sol={k: 0.0 for k in ("Horizontal", "North", "East", "South", "West")})
    kw = {"theta_i": 20.0, "phi_int_w_m2": 3.0, "c_m_wh_m2k": 45.0}
    with_tb = seasonal_heating_need(cfg, climate, **kw)
    without = seasonal_heating_need(cfg, climate, delta_u_tb=0.0, **kw)
    assert with_tb.h_tr_w_k - without.h_tr_w_k == pytest.approx(
        model.bH["ThermalBridges"]["Original"] * 1000.0
    )
    assert without.h_tr_w_k == pytest.approx(transmission_conductance(cfg))
