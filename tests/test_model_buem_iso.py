"""ModelBUEM: direct ISO 13790 solve, mass schemes, controlled temperature,
opaque mass-exterior split and per-element b-factors."""
from __future__ import annotations

import copy

import numpy as np
import pandas as pd
import pytest

from buem.config.cfg_attribute import cfg as DEFAULT_CFG
from buem.thermal.model_buem import ModelBUEM


def _run(**overrides):
    cfg = copy.deepcopy(DEFAULT_CFG)
    method = overrides.pop("method", "lp")
    cfg.update(overrides)
    m = ModelBUEM(cfg)
    m.sim_model(method=method)
    return m


@pytest.mark.parametrize("scheme", ["euler", "cn"])
@pytest.mark.parametrize("control", ["air", "operative"])
def test_lp_and_direct_iso_solve_agree(scheme, control):
    """The least-energy LP and the hour-by-hour ISO procedure return the
    same loads: the dead band has one causal solution."""
    lp = _run(mass_scheme=scheme, comfort_control=control)
    iso = _run(mass_scheme=scheme, comfort_control=control, method="iso")
    np.testing.assert_allclose(iso.Q_HC, lp.Q_HC, atol=5e-3)
    np.testing.assert_allclose(iso.T_air, lp.T_air, atol=1e-3)


def test_lp_and_direct_iso_agree_with_setback_schedule():
    idx = DEFAULT_CFG["weather"].index
    lb = pd.Series(np.where(idx.hour.isin(range(7, 23)), 20.0, 16.0), index=idx)
    lp = _run(comfortT_lb=lb, comfortT_ub=26.0, mass_scheme="cn")
    iso = _run(comfortT_lb=lb, comfortT_ub=26.0, mass_scheme="cn", method="iso")
    assert iso.heating_load.sum() == pytest.approx(lp.heating_load.sum(), rel=1e-4)


def test_operative_control_holds_operative_temperature():
    m = _run(comfortT_lb=20.0, comfortT_ub=26.0, comfort_control="operative", method="iso")
    t_op = 0.3 * m.T_air + 0.7 * m.T_sur
    assert t_op.min() >= 20.0 - 1e-6
    assert t_op.max() <= 26.0 + 1e-6
    heating = m.heating_load > 0
    np.testing.assert_allclose(t_op[heating], 20.0, atol=1e-6)


def test_iso_mass_exterior_split_raises_losses():
    """H_tr,em = 1/(1/H_op - 1/H_ms) restores the full opaque conductance,
    so heating is higher than with H_tr,em = H_op."""
    iso = _run(h_tr_em_method="iso", method="iso")
    direct = _run(h_tr_em_method="direct", method="iso")
    assert iso.heating_load.sum() > direct.heating_load.sum()


def test_element_b_factor_used_under_component_u():
    """A ground-floor element with b_tr = 0.5 halves its conductance even
    when the component carries a single U-value."""
    cfg = copy.deepcopy(DEFAULT_CFG)
    floor = cfg["components"]["Floor"]
    if floor.get("U") is None:
        floor["U"] = floor["elements"][0].get("U", 0.5)
    for e in floor["elements"]:
        e.pop("U", None)
        e["b_transmission"] = 0.5
    m = ModelBUEM(cfg)
    m._initEnvelop()
    area = sum(float(e["area"]) for e in floor["elements"])
    assert m.bH["Floor"]["Original"] == pytest.approx(float(floor["U"]) * area * 0.5 / 1000)


def test_unknown_solve_method_rejected():
    with pytest.raises(ValueError):
        _run(method="simplex")


def test_sky_radiation_of_opaque_elements_adds_heating():
    """ISO 13790 §11.3.5 sky radiation on walls and roofs is a net loss, so
    it raises heating against the windows-only formulation."""
    loads = {}
    for mode in ("iso", "windows_only"):
        cfg = copy.deepcopy(DEFAULT_CFG)
        cfg["sky_radiation"] = mode
        m = ModelBUEM(cfg)
        m.sim_model(method="iso")
        loads[mode] = float(np.sum(m.heating_load))
    assert loads["iso"] > loads["windows_only"]


def test_unknown_sky_radiation_mode_rejected():
    cfg = copy.deepcopy(DEFAULT_CFG)
    cfg["sky_radiation"] = "none"
    with pytest.raises(ValueError, match="sky_radiation"):
        ModelBUEM(cfg).sim_model(method="iso")
