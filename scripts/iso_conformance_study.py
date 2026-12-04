"""ISO 13790 / TABULA conformance study on a stratified sample of real buildings.

Sub-commands
------------
``tabula``
    Heating demand of each sampled building from buem's hourly solve
    against the TABULA seasonal method on the same building configuration
    (:mod:`buem.analysis.tabula_method`). Every variant sets all modelling
    options explicitly, so the effect of each one is measured on the same
    code. ``legacy`` reproduces the earlier behaviour (TABULA ``c_m`` taken
    as kJ/(m²K), element ``b_transmission`` ignored under a component-level
    U, TABULA ``F_red_htr1`` in the hourly solve, H_tr,em = H_tr,op); the
    ``t20`` variants then remove these one at a time, cumulatively, at a
    heating-only set-point of 20 °C (upper bound 30 °C) as in TABULA, and
    finally switch the mass scheme to Crank-Nicolson and the controlled
    temperature to the operative temperature.

    References: ``tab_std`` (TABULA reference climate), ``tab_wx`` (TABULA
    method on the same hourly weather, heating days below
    ``Theta_e_Base``), ``tab_wx_nofred`` (same, ``F_red`` = 1).

``schemes``
    Mass-node integration (forward Euler and Crank-Nicolson at one-hour
    steps) against a one-minute Crank-Nicolson reference, at the
    configuration's ``c_m`` and at a 3.6x smaller value.

``warmup``
    Direct ISO solve started from a fixed mass temperature, with and
    without a warm-up period, against the periodic solution.

``setpoints``
    Annual heating, cooling and peak for alternative comfort bands,
    set-back schedules and a heating-limit rule, with solve times.

``population``
    Cumulative model changes (earlier model; ISO/TABULA fixes; sky
    radiation of opaque elements; EN ISO 6946 surface resistances; heat
    recovery; 20-26 degC air; operative control; night and away setback;
    heating limit 15 degC) on every residential building of
    a batch run (``--population``), plus the TABULA seasonal method on the
    envelope with and without surface resistances. Summarised against CBS
    by ``scripts/summarize_population_study.py``.

Usage (buem_env)::

    python scripts/iso_conformance_study.py tabula \\
        --sample-csv ../buem-paper/data/per_building.csv.gz --n 3 --workers 8 \\
        --out validation/NL/tabula/iso_conformance_tabula.csv
"""
from __future__ import annotations

import argparse
import copy
import dataclasses
import logging
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
LOENEN = REPO / "src" / "buem" / "data" / "buildings" / "netherlands" / "Loenen"
WH_TO_KJ = 3.6

_STATE: dict = {}
_PER_BUILDING_ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError,
                        AttributeError, RuntimeError, ZeroDivisionError)


# ---------------------------------------------------------------- workers
def _init(year: int, provider: str, region_code: str) -> None:
    """Per-process pipeline state, set up as a population run does."""
    try:
        from dotenv import load_dotenv
        load_dotenv(REPO / ".env")
    except ImportError:
        pass
    logging.getLogger().setLevel(logging.ERROR)
    from buem.analysis import batch

    cfg = batch.BatchConfig(source_kind="csv", data_dir=str(LOENEN), country="NL",
                            region_code=region_code, provider=provider, year=year)
    source = batch.build_source(cfg.source_kind, cfg.source_path)
    u_over = batch._load_u_value_overrides(cfg)
    service = batch._load_region_table(cfg, "service_building_reference.csv", "study")
    measures = batch._load_region_table(cfg, "refurbishment_measure_reference.csv", "study")
    weather = batch._batch_weather(source, cfg)
    batch._worker_init(cfg.source_kind, str(cfg.source_path), cfg.country, weather,
                       u_over, service, measures, cfg.region_code)
    _STATE["batch"] = batch
    _STATE["tabula"] = pd.read_csv(LOENEN / "tabula.csv").set_index("id")


def _cfg(bid: int) -> dict:
    from buem.analysis.provider_comparison import building_attrs_from
    from buem.config.cfg_building import CfgBuilding
    from buem.integration.scripts.attribute_builder import AttributeBuilder

    batch = _STATE["batch"]
    building = batch._WORKER_MAPPER.map_building(bid)
    attrs = dict(building_attrs_from(building))
    attrs["weather"] = batch._WORKER_WEATHER
    attrs["use_provided_weather"] = True
    attrs["residential_units"] = batch._residential_units(batch._source_row(bid))
    attrs["eta_ve_rec"] = building.thermal.eta_ve_rec
    attrs["region_code"] = batch._WORKER_REGION_CODE
    merged = AttributeBuilder(payload_attrs=attrs, building_id=str(bid)).build()
    return CfgBuilding(merged).to_cfg_dict()


def _tabula_row(bid: int) -> pd.Series:
    batch = _STATE["batch"]
    vid = batch._source_row(bid)["tabula_variant_code_id"]
    return _STATE["tabula"].loc[vid]


def _solve(cfg: dict, **kwargs) -> dict:
    from buem.thermal.model_buem import ModelBUEM

    m = ModelBUEM(cfg)
    t0 = time.perf_counter()
    m.sim_model(**kwargs)
    dt = time.perf_counter() - t0
    return {
        "heat_kWh": float(np.sum(m.heating_load)),
        "cool_kWh": float(-np.sum(m.cooling_load)),
        "peak_kW": float(np.max(m.heating_load)),
        "cool_peak_kW": float(-np.min(m.cooling_load)),
        "solve_s": dt,
    }


def _diagnostics(cfg: dict, trow: pd.Series) -> dict:
    """Network conductances and buem's own gains over TABULA heating days."""
    from buem.analysis import tabula_method as tm
    from buem.thermal.model_buem import ModelBUEM

    m = ModelBUEM(copy.deepcopy(cfg))
    m._initPara()
    m._initEnvelop()
    m._init5R1C()
    H = {k: v.get("Original", 0.0) * 1000 for k, v in m.bH.items()}
    h_win = H.get("Windows", 0.0)
    h_op = sum(H.get(k, 0.0) for k in ("Walls", "Roof", "Floor", "Doors"))
    h_ve = H.get("Ventilation", 0.0)
    h_is, h_ms = m.bH_is * 1000, m.bH_ms * 1000

    def series(*hs: float) -> float:
        return 1.0 / sum(1.0 / h for h in hs if h > 0)

    # Steady-state air-to-exterior conductance of the 5R1C network with
    # H_tr,em = H_tr,op and with ISO's H_tr,em split.
    eff_impl = h_ve + series(h_is, h_win + series(h_ms, h_op))
    h_em_iso = 1.0 / (1.0 / h_op - 1.0 / h_ms)
    eff_iso = h_ve + series(h_is, h_win + series(h_ms, h_em_iso))
    mask = tm.heating_day_mask(cfg["weather"]["T"], float(trow["Theta_e_Base"])).to_numpy()
    q_int = np.asarray(cfg["Q_ig"], float) + np.asarray(cfg["elecLoad"], float)
    return {
        "H_tr_sumUA": h_win + h_op, "H_ve": h_ve, "H_is": h_is, "H_ms": h_ms,
        "H_eff_impl": eff_impl, "H_eff_iso": eff_iso,
        "eff_ratio_impl": eff_impl / (h_win + h_op + h_ve),
        "eff_ratio_iso": eff_iso / (h_win + h_op + h_ve),
        "buem_int_hs_kWh": float(q_int[mask].sum()),
        "buem_int_year_kWh": float(q_int.sum()),
        "buem_solwin_hs_kWh": float(np.asarray(m.profiles["bQ_sol_Windows"])[mask].sum()),
        "buem_solopq_hs_kWh": float(np.asarray(m.profiles["bQ_sol_Opaque"])[mask].sum()),
    }


# ------------------------------------------------------- cfg variations
def honour_element_b(cfg: dict) -> dict:
    """Move a component-level U onto its elements so each element's own
    ``b_transmission`` is used whatever the model version."""
    c = copy.deepcopy(cfg)
    for name, comp in c["components"].items():
        if name.lower() == "ventilation" or comp.get("U") is None:
            continue
        if any("b_transmission" in e for e in comp.get("elements", [])):
            for e in comp["elements"]:
                e.setdefault("U", comp["U"])
            comp["U"] = None
    return c


def ignore_element_b(cfg: dict) -> dict:
    """Earlier behaviour: under a component-level U, every element takes the
    component's ``b_transmission`` (default 1)."""
    c = copy.deepcopy(cfg)
    for name, comp in c["components"].items():
        if name.lower() == "ventilation" or comp.get("U") is None:
            continue
        for e in comp.get("elements", []):
            e["b_transmission"] = comp.get("b_transmission", 1.0)
    return c


def heating_only(cfg: dict, lb: float = 20.0, ub: float = 30.0) -> dict:
    c = copy.deepcopy(cfg)
    c["comfortT_lb"], c["comfortT_ub"] = lb, ub
    return c


def legacy(cfg: dict, trow: pd.Series) -> dict:
    """Configuration reproducing the earlier model behaviour."""
    c = ignore_element_b(cfg)
    c.update(c_m=float(trow["c_m"]), F_red_htr=float(trow["F_red_htr1"]),
             h_tr_em_method="direct", mass_scheme="euler", comfort_control="air",
             sky_radiation="windows_only")
    return c


# ---------------------------------------------------------- sub-commands
def run_tabula(row: dict) -> list[dict]:
    from buem.analysis import tabula_method as tm
    from buem.thermal.model_buem import ModelBUEM

    bid = int(row["building_feature_id"])
    out: list[dict] = []
    base = _cfg(bid)
    trow = _tabula_row(bid)
    c_m_wh = float(trow["c_m"])
    meta = {**row, "A_ref": float(base["A_ref"]), "cfg_c_m": float(base["c_m"]),
            "cfg_F_red": float(base.get("F_red_htr", 1.0)),
            "tabula_c_m": c_m_wh, "tabula_F_red": float(trow["F_red_htr1"])}

    def rec(variant: str, res: dict) -> None:
        out.append({**meta, "variant": variant, **res})

    old = legacy(base, trow)
    rec("legacy", _solve(old))
    rec("default", _solve(base))
    rec("diag", _diagnostics(honour_element_b(base), trow))
    rec("t20", _solve(heating_only(old)))
    v = heating_only(honour_element_b(base))
    v.update({k: old[k] for k in ("c_m", "F_red_htr", "h_tr_em_method", "mass_scheme",
                                  "comfort_control")})
    rec("t20+floorb", _solve(v))
    v["c_m"] = c_m_wh * WH_TO_KJ
    rec("t20+floorb+cm", _solve(v))
    v["F_red_htr"] = 1.0
    rec("t20+floorb+cm+nofred", _solve(v))
    v["h_tr_em_method"] = "iso"
    rec("t20+fixes", _solve(v))
    v["mass_scheme"] = "cn"
    rec("t20+fixes+cn", _solve(v))
    v["comfort_control"] = "operative"
    rec("t20+fixes+cn+op", _solve(v))

    # TABULA method on the corrected configuration (b-factors honoured).
    ref_cfg = honour_element_b(base)
    std = tm.tabula_reference_climate(trow)
    m = ModelBUEM(copy.deepcopy(ref_cfg))
    m._initPara()
    m._initEnvelop()
    m._init5R1C()
    wx = tm.climate_from_weather(ref_cfg["weather"]["T"], m._irrad_surf,
                                 base_temperature=float(trow["Theta_e_Base"]))
    common = {"theta_i": float(trow["theta_i"]), "phi_int_w_m2": float(trow["phi_int"]),
              "c_m_wh_m2k": c_m_wh}
    for name, clim, fred in (("tab_std", std, float(trow["F_red_htr1"])),
                             ("tab_wx", wx, float(trow["F_red_htr1"])),
                             ("tab_wx_nofred", wx, 1.0)):
        r = tm.seasonal_heating_need(ref_cfg, clim, f_red=fred, **common)
        rec(name, {"heat_kWh": r.q_h_nd, "q_ht": r.q_ht, "q_sol": r.q_sol,
                   "q_int": r.q_int, "eta": r.eta, "tau_h": r.tau_h,
                   "heating_days": clim.heating_days, "theta_e": clim.theta_e})
    return out


def _network(cfg: dict):
    """Assembled network, node gains and comfort bounds of a configuration."""
    from buem.thermal.iso_hourly import Network5R1C
    from buem.thermal.model_buem import ModelBUEM

    m = ModelBUEM(cfg)
    _, _, meta = m.prepare()
    net = Network5R1C(H_ve=meta["H_ve"], H_is=meta["H_is"], H_w=meta["H_windows"],
                      H_ms=meta["H_ms"], H_em=meta["H_tr_em"], C_m=meta["C_m"],
                      dt=meta["step"])
    gains = (meta["Q_air"], meta["Q_surface"], meta["Q_mass"], meta["T_e"])
    return net, gains, m.bT_comf_lb, m.bT_comf_ub


def run_schemes(row: dict, substeps: int = 60) -> list[dict]:
    from buem.thermal.iso_hourly import solve_hourly

    bid = int(row["building_feature_id"])
    base = _cfg(bid)
    out = []
    for label, c_m in (("c_m", float(base["c_m"])), ("c_m/3.6", float(base["c_m"]) / WH_TO_KJ)):
        for band in ((18.0, 21.0), (20.0, 26.0)):
            cfg = heating_only(base, *band)
            cfg["c_m"] = c_m
            net, gains, lb, ub = _network(cfg)
            fine = dataclasses.replace(net, dt=net.dt / substeps)
            rep = [np.repeat(g, substeps) for g in (*gains, lb, ub)]
            ref = solve_hourly(fine, *rep, scheme="cn")
            q_ref = ref.Q_HC.reshape(-1, substeps).mean(axis=1)
            t_ref = ref.T_air.reshape(-1, substeps).mean(axis=1)
            tm_ref = ref.T_m.reshape(-1, substeps).mean(axis=1)
            for scheme in ("euler", "cn"):
                r = solve_hourly(net, *gains, lb, ub, scheme=scheme)
                out.append({
                    **row, "c_m_case": label, "c_m": c_m, "band": f"{band[0]:g}-{band[1]:g}",
                    "scheme": scheme, "tau_h": net.time_constant_h(),
                    "euler_factor": 1 - net.dt * (net.H_ms + net.H_em) / net.C_m,
                    "heat_kWh": float(np.maximum(r.Q_HC, 0).sum()),
                    "cool_kWh": float(-np.minimum(r.Q_HC, 0).sum()),
                    "peak_kW": float(r.Q_HC.max()),
                    "ref_heat_kWh": float(np.maximum(q_ref, 0).sum()),
                    "ref_cool_kWh": float(-np.minimum(q_ref, 0).sum()),
                    "ref_peak_kW": float(q_ref.max()),
                    "rmse_Q_kW": float(np.sqrt(np.mean((r.Q_HC - q_ref) ** 2))),
                    "rmse_Tm_K": float(np.sqrt(np.mean((r.T_m - tm_ref) ** 2))),
                    "rmse_Tair_K": float(np.sqrt(np.mean((r.T_air - t_ref) ** 2))),
                    "Tm_hourly_jump_std": float(np.std(np.diff(r.T_m))),
                })
    return out


def run_warmup(row: dict) -> list[dict]:
    from buem.thermal.iso_hourly import solve_hourly

    bid = int(row["building_feature_id"])
    base = _cfg(bid)
    out = []
    jan, week = slice(0, 31 * 24), slice(0, 7 * 24)
    for band in ((18.0, 21.0), (20.0, 26.0)):
        cfg = heating_only(base, *band)
        cfg["mass_scheme"] = "cn"
        net, gains, lb, ub = _network(cfg)
        args = (net, *gains, lb, ub)
        t0 = time.perf_counter()
        per = solve_hourly(*args, scheme="cn")
        t_per = time.perf_counter() - t0
        h_per = np.maximum(per.Q_HC, 0)
        common = {**row, "band": f"{band[0]:g}-{band[1]:g}", "tau_h": net.time_constant_h(),
                  "periodic_heat_kWh": float(h_per.sum()),
                  "periodic_Tm0": per.T_m_start, "periodic_passes": per.passes}
        out.append({**common, "T0": "periodic", "warmup_days": np.nan, "solve_s": t_per,
                    "heat_err": 0.0, "jan_err": 0.0, "week1_err": 0.0, "Tm_start_err_K": 0.0})
        for T0 in (5.0, 12.0, 20.0):
            for days in (0, 1, 3, 7, 14, 30, 365):
                t0 = time.perf_counter()
                r = solve_hourly(*args, scheme="cn", initial=T0, warmup_hours=days * 24)
                dt = time.perf_counter() - t0
                h = np.maximum(r.Q_HC, 0)
                out.append({**common, "T0": T0, "warmup_days": days, "solve_s": dt,
                            "heat_err": float(h.sum() / h_per.sum() - 1),
                            "jan_err": float(h[jan].sum() / h_per[jan].sum() - 1),
                            "week1_err": float(h[week].sum() / h_per[week].sum() - 1),
                            "Tm_start_err_K": float(r.T_m_start - per.T_m_start)})
    return out


def _setback_series(cfg: dict, day: float, setback: float, *, away: bool) -> pd.Series:
    """Lower bound ``day`` while occupants are home and awake, ``setback``
    while all sleep (and, with ``away``, while nobody is home)."""
    idx = cfg["weather"].index
    sleeping = np.asarray(cfg["occ_sleeping"], float) > 0.5
    lb = np.full(len(idx), day)
    lb[sleeping] = setback
    if away:
        lb[np.asarray(cfg["occ_nothome"], float) > 0.5] = setback
    return pd.Series(lb, index=idx)


def _heating_limit(cfg: dict, lb, limit: float = 15.0, floor: float = 12.0) -> pd.Series:
    """Lower bound dropped to ``floor`` on days whose mean outdoor
    temperature exceeds ``limit`` (no heating on warm days)."""
    T = cfg["weather"]["T"]
    daily = T.groupby(T.index.normalize()).transform("mean").to_numpy()
    lb = np.broadcast_to(np.asarray(lb, float), (len(T),)).copy()
    lb[daily > limit] = floor
    return pd.Series(lb, index=T.index)


def run_setpoints(row: dict) -> list[dict]:
    bid = int(row["building_feature_id"])
    base = _cfg(bid)
    base["mass_scheme"] = "cn"
    out = []

    def case(name: str, lb, ub: float, control: str = "air") -> None:
        c = copy.deepcopy(base)
        c["comfortT_lb"], c["comfortT_ub"], c["comfort_control"] = lb, ub, control
        for method in ("lp", "iso"):
            out.append({**row, "A_ref": float(base["A_ref"]), "case": name, "control": control,
                        "method": method, **_solve(copy.deepcopy(c), method=method)})

    sb_night = _setback_series(base, 20.0, 16.0, away=False)
    sb_away = _setback_series(base, 20.0, 16.0, away=True)
    for control in ("air", "operative"):
        case("18-21", 18.0, 21.0, control)
        case("20-24", 20.0, 24.0, control)
        case("20-26", 20.0, 26.0, control)
        case("20/16 night -26", sb_night, 26.0, control)
        case("20/16 night+away -26", sb_away, 26.0, control)
        case("20-26 limit15", _heating_limit(base, 20.0), 26.0, control)
        case("20/16 night+away -26 limit15", _heating_limit(base, sb_away), 26.0, control)
        case("21/17 night -26", _setback_series(base, 21.0, 17.0, away=False), 26.0, control)
    return out


def without_surface_resistance(cfg: dict) -> dict:
    """Opaque U-values as 1/R_c, i.e. without the EN ISO 6946 surface
    resistances (the convention of the earlier Dutch envelope table)."""
    from buem.buildings.mapping.tabula_helpers import OPAQUE_SURFACE_RESISTANCE

    rs = {"Walls": OPAQUE_SURFACE_RESISTANCE["Wall"], "Roof": OPAQUE_SURFACE_RESISTANCE["Roof"],
          "Floor": OPAQUE_SURFACE_RESISTANCE["Floor"]}
    c = copy.deepcopy(cfg)
    for name, r in rs.items():
        comp = c["components"].get(name)
        if not comp:
            continue
        if comp.get("U"):
            comp["U"] = 1.0 / (1.0 / float(comp["U"]) - r)
        for e in comp.get("elements", []):
            if e.get("U"):  # party walls carry U = 0
                e["U"] = 1.0 / (1.0 / float(e["U"]) - r)
    return c


def conformance_options(cfg: dict) -> dict:
    """Corrected ISO 13790 options, stated explicitly."""
    c = honour_element_b(cfg)
    c.update(F_red_htr=1.0, h_tr_em_method="iso", mass_scheme="cn", comfort_control="air",
             sky_radiation="iso")
    return c


def run_population(row: dict) -> list[dict]:
    """Cumulative model changes on one building, each solved with the direct
    ISO procedure (identical loads to the LP), plus the TABULA seasonal
    method on the same envelope with and without surface resistances."""
    from buem.analysis import tabula_method as tm
    from buem.config.setback import apply_heating_limit, apply_setback
    from buem.thermal.model_buem import ModelBUEM

    bid = int(row["building_feature_id"])
    built = _cfg(bid)
    trow = _tabula_row(bid)
    eta_rec = float(built.get("eta_ve_rec", 0.0) or 0.0)
    # Every step states comfort bounds, control and heat recovery itself,
    # so the result does not depend on the package defaults.
    base = copy.deepcopy(built)
    base.update(comfortT_lb=18.0, comfortT_ub=21.0, comfort_control="air",
                setback_profile=None, heating_limit_T=None, eta_ve_rec=0.0)
    old_env = without_surface_resistance(base)
    meta = {**row, "A_ref": float(base["A_ref"]), "eta_ve_rec": eta_rec}
    steps: list[tuple[str, dict]] = []
    steps.append(("S0 v6.6.1 model", legacy(old_env, trow)))
    s = conformance_options(old_env)
    s.update(c_m=float(trow["c_m"]) * WH_TO_KJ, sky_radiation="windows_only")
    steps.append(("S1 ISO/TABULA fixes", s))
    s = copy.deepcopy(s)
    s["sky_radiation"] = "iso"
    steps.append(("S2 sky radiation", s))
    s = conformance_options(base)
    s["c_m"] = float(trow["c_m"]) * WH_TO_KJ
    steps.append(("S3 surface resistances", s))
    s = copy.deepcopy(s)
    s["eta_ve_rec"] = eta_rec
    steps.append(("S4 heat recovery", s))
    s = heating_only(s, 20.0, 26.0)
    steps.append(("S5 20-26 air", s))
    s = copy.deepcopy(s)
    s["comfort_control"] = "operative"
    steps.append(("S6 20-26 operative", s))
    s = copy.deepcopy(s)
    s["setback_profile"] = "night_and_away"
    s = apply_setback(s)
    steps.append(("S7 night+away setback", s))
    s = copy.deepcopy(s)
    s["heating_limit_T"] = 15.0
    s = apply_heating_limit(s)
    steps.append(("S8 heating limit 15", s))

    out = []
    for name, c in steps:
        res = _solve(copy.deepcopy(c), method="iso")
        out.append({**meta, "variant": name, **res})

    common = {"theta_i": float(trow["theta_i"]), "phi_int_w_m2": float(trow["phi_int"]),
              "c_m_wh_m2k": float(trow["c_m"])}
    with_rec = copy.deepcopy(base)
    with_rec["eta_ve_rec"] = eta_rec
    for name, env in (("TABULA 1/Rc", old_env), ("TABULA with Rs", base),
                      ("TABULA with Rs+HR", with_rec)):
        ref_cfg = honour_element_b(env)
        m = ModelBUEM(copy.deepcopy(ref_cfg))
        m._initPara()
        m._initEnvelop()
        m._init5R1C()
        wx = tm.climate_from_weather(ref_cfg["weather"]["T"], m._irrad_surf,
                                     base_temperature=float(trow["Theta_e_Base"]))
        r = tm.seasonal_heating_need(ref_cfg, wx, f_red=float(trow["F_red_htr1"]), **common)
        out.append({**meta, "variant": name, "heat_kWh": r.q_h_nd})
    return out


def population(path: Path) -> pd.DataFrame:
    """Every successfully simulated residential building of a batch run."""
    pb = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
    pb = pb[(pb["status"] == "ok") & pb["building_type"].isin(["SFH", "TH", "MFH", "AB"])]
    cols = [c for c in ("building_feature_id", "building_type", "construction_year_class",
                        "refurbishment_variant", "residential_units") if c in pb]
    return pb[cols].reset_index(drop=True)


def _worker(fn_name: str, row: dict) -> list[dict]:
    try:
        return globals()[fn_name](row)
    except _PER_BUILDING_ERRORS as exc:  # one building must not stop the study
        return [{**row, "variant": "error", "error": f"{type(exc).__name__}: {exc}"}]


def sample(path: Path, n: int, seed: int = 2026) -> pd.DataFrame:
    """``n`` buildings per (building_type, construction_year_class),
    the same stratified draw as the paper's sensitivity runs."""
    pb = pd.read_csv(path)
    pb = pb[pb["status"] == "ok"]
    rng = np.random.default_rng(seed)
    s = (pb.sample(frac=1, random_state=int(rng.integers(2**31)))
         .groupby(["building_type", "construction_year_class"]).head(n))
    cols = ["building_feature_id", "building_type", "construction_year_class",
            "refurbishment_variant"]
    return s[cols].reset_index(drop=True)


COMMANDS = {"tabula": "run_tabula", "schemes": "run_schemes", "warmup": "run_warmup",
            "setpoints": "run_setpoints", "population": "run_population"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=sorted(COMMANDS))
    ap.add_argument("--sample-csv", type=Path,
                    default=REPO.parent / "buem-paper" / "data" / "per_building.csv.gz")
    ap.add_argument("--population", type=Path, default=None,
                    help="batch-run parquet: run every ok residential building instead of a sample")
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--limit", type=int, default=None, help="first N sampled buildings only")
    ap.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 1))
    ap.add_argument("--year", type=int, default=2018)
    ap.add_argument("--provider", default="merra-2")
    ap.add_argument("--region-code", default="GM0200")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)

    rows = (population(args.population) if args.population else
            sample(args.sample_csv, args.n)).to_dict("records")
    if args.limit:
        rows = rows[: args.limit]
    print(f"{len(rows)} buildings, {args.workers} workers", flush=True)
    fn = COMMANDS[args.command]
    results: list[dict] = []
    with ProcessPoolExecutor(args.workers, initializer=_init,
                             initargs=(args.year, args.provider, args.region_code)) as ex:
        for i, res in enumerate(ex.map(_worker, [fn] * len(rows), rows), 1):
            results.extend(res)
            if i % 5 == 0:
                print(f"  {i}/{len(rows)}", flush=True)
    df = pd.DataFrame(results)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(args.out, index=False)
    if "variant" in df and (df["variant"] == "error").any():
        errs = df[df["variant"] == "error"]
        print(f"{len(errs)} building(s) failed:\n{errs[['building_feature_id', 'error']].to_string()}")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
