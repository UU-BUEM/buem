"""TABULA seasonal heating-need method, applied to a buem building configuration.

Implements the energy balance of the TABULA calculation method (Loga, Stein
and Diefenbach 2016, "TABULA building typologies in 20 European countries",
Energy and Buildings 132, 4-12; method after EN ISO 13790 seasonal balance):

.. math::

    Q_{ht}  &= 0.024\\,F_{red}\\,(H_{tr} + H_{ve})\\,(\\theta_i - \\theta_e)\\,d_{hs} \\\\
    Q_{sol} &= \\sum_j F_{sh,j}\\,(1-F_f)\\,F_w\\,g_{gl,j}\\,A_{w,j}\\,I_{sol,j} \\\\
    Q_{int} &= 0.024\\,\\varphi_{int}\\,A_{ref}\\,d_{hs} \\\\
    \\gamma  &= (Q_{sol} + Q_{int}) / Q_{ht}, \\quad
    \\tau = c_m A_{ref} / (H_{tr} + H_{ve}), \\quad a = 0.8 + \\tau / 30 \\\\
    \\eta    &= (1-\\gamma^a)/(1-\\gamma^{a+1}) \\\\
    Q_{h,nd} &= Q_{ht} - \\eta\\,(Q_{sol} + Q_{int})

with :math:`H_{tr} = \\sum b_{tr} U A` (+ thermal-bridge surcharge
:math:`\\Delta U_{tb} \\sum b_{tr} A`),:math:`H_{ve} = 0.34\\,(n_{use}+n_{inf})\\,h_{room}A_{ref}`,
:math:`c_m` in Wh/(m²K) and :math:`\\tau` in hours.

The method is evaluated on the *same* building configuration buem simulates
(element areas, orientations, U-values, b-factors, glazing), so a difference
between this estimate and buem's hourly result isolates calculation method,
set-point and climate rather than envelope data. The climate can be TABULA's
own national reference (:func:`tabula_reference_climate`) or derived from the
hourly weather series buem is driven with (:func:`climate_from_weather`).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

#: Volumetric heat capacity of air used by TABULA [Wh/(m³K)].
TABULA_RHO_C_AIR = 0.34
#: TABULA gain-utilisation parameters (EN ISO 13790 seasonal method).
A_H0 = 0.8
TAU_H0 = 30.0
#: Orientation bins (pvlib azimuth convention, degrees from north).
_ORIENTATIONS = ("North", "East", "South", "West")


@dataclass
class SeasonalClimate:
    """Heating-season climate for the seasonal balance.

    ``i_sol`` maps an orientation key (``"Horizontal"``, ``"North"``,
    ``"East"``, ``"South"``, ``"West"``) to the solar irradiation received
    over the heating season [kWh/m²]. ``i_sol_by_element``, when set,
    overrides the orientation lookup per window element id with the
    element's own plane-of-array irradiation over the heating season.
    """

    heating_days: float
    theta_e: float
    i_sol: dict[str, float]
    i_sol_by_element: dict[str, float] = field(default_factory=dict)


@dataclass
class SeasonalResult:
    """Components of the seasonal balance, all in kWh per year."""

    q_ht: float
    q_sol: float
    q_int: float
    gamma: float
    tau_h: float
    eta: float
    q_h_nd: float
    h_tr_w_k: float
    h_ve_w_k: float
    a_ref: float

    @property
    def q_h_nd_kwh_m2(self) -> float:
        return self.q_h_nd / self.a_ref


def tabula_reference_climate(tabula_row: pd.Series) -> SeasonalClimate:
    """TABULA's national reference climate from one ``tabula.csv`` row."""
    return SeasonalClimate(
        heating_days=float(tabula_row["HeatingDays"]),
        theta_e=float(tabula_row["Theta_e"]),
        i_sol={
            "Horizontal": float(tabula_row["I_Sol_Hor"]),
            "North": float(tabula_row["I_Sol_North"]),
            "East": float(tabula_row["I_Sol_East"]),
            "South": float(tabula_row["I_Sol_South"]),
            "West": float(tabula_row["I_Sol_West"]),
        },
    )


def heating_day_mask(temperature: pd.Series, base_temperature: float) -> pd.Series:
    """Hourly boolean mask of heating days: days whose mean external
    temperature lies below ``base_temperature`` (TABULA ``Theta_e_Base``)."""
    daily = temperature.groupby(temperature.index.normalize()).transform("mean")
    return daily < base_temperature


def climate_from_weather(
    temperature: pd.Series,
    poa_kw_m2: pd.DataFrame,
    *,
    base_temperature: float,
) -> SeasonalClimate:
    """Seasonal climate derived from an hourly weather series.

    Heating days are the days whose mean temperature is below
    ``base_temperature``; ``theta_e`` is the mean temperature over those
    days; each window element's irradiation is its plane-of-array
    irradiance (``poa_kw_m2``, kW/m², one column per element id) summed
    over the heating-day hours.
    """
    mask = heating_day_mask(temperature, base_temperature)
    hours = int(mask.sum())
    theta_e = float(temperature[mask].mean()) if hours else float("nan")
    by_element = {
        str(col): float(poa_kw_m2.loc[mask.to_numpy(), col].sum())
        for col in poa_kw_m2.columns
    }
    return SeasonalClimate(
        heating_days=hours / 24.0,
        theta_e=theta_e,
        i_sol={},
        i_sol_by_element=by_element,
    )


def orientation_of(azimuth: float | None, tilt: float | None) -> str:
    """Orientation bin of a surface: horizontal below 45° tilt, otherwise
    the nearest of the four cardinal directions."""
    if tilt is not None and float(tilt) < 45.0:
        return "Horizontal"
    if azimuth is None:
        raise ValueError("A vertical window needs an azimuth.")
    idx = int(((float(azimuth) % 360.0) + 45.0) // 90.0) % 4
    return _ORIENTATIONS[idx]


def transmission_conductance(cfg: dict) -> float:
    """:math:`H_{tr} = \\sum b_{tr} U A` over all opaque and glazed
    elements of ``cfg['components']`` [W/K].

    Each element uses its own ``U`` when given, otherwise the component's;
    its own ``b_transmission`` when given, otherwise the component's,
    otherwise 1.
    """
    total = 0.0
    for name, comp in cfg["components"].items():
        if name.lower() == "ventilation":
            continue
        comp_u = comp.get("U")
        comp_b = comp.get("b_transmission", 1.0)
        for e in comp.get("elements", []):
            u = e.get("U", comp_u)
            if u is None:
                raise ValueError(f"{name} element {e.get('id')} has no U-value.")
            b = e.get("b_transmission", comp_b)
            total += float(u) * float(e["area"]) * float(b)
    return total


def window_solar_gain(cfg: dict, climate: SeasonalClimate) -> float:
    """Seasonal solar gain through all windows [kWh]."""
    comp = cfg["components"].get("Windows", {})
    g_default = float(cfg["g_gl_n_Window"])
    frame = (1.0 - float(cfg["F_f"])) * float(cfg["F_w"])
    total = 0.0
    for e in comp.get("elements", []):
        orient = orientation_of(e.get("azimuth"), e.get("tilt"))
        f_sh = float(cfg["F_sh_hor"]) if orient == "Horizontal" else float(cfg["F_sh_vert"])
        eid = str(e.get("id"))
        if climate.i_sol_by_element:
            key = str(e.get("surface", eid))
            i_sol = climate.i_sol_by_element.get(key, climate.i_sol_by_element.get(eid))
            if i_sol is None:
                raise KeyError(f"No irradiation for window {eid}.")
        else:
            i_sol = climate.i_sol[orient]
        g = float(e.get("g_gl", g_default))
        total += f_sh * frame * g * float(e["area"]) * i_sol
    return total


def gain_utilisation(gamma: float, tau_h: float) -> float:
    """EN ISO 13790 / TABULA heating gain-utilisation factor."""
    a = A_H0 + tau_h / TAU_H0
    if gamma <= 0:
        return 1.0
    if abs(gamma - 1.0) < 1e-9:
        return a / (a + 1.0)
    return (1.0 - gamma**a) / (1.0 - gamma ** (a + 1.0))


def seasonal_heating_need(
    cfg: dict,
    climate: SeasonalClimate,
    *,
    theta_i: float,
    phi_int_w_m2: float,
    c_m_wh_m2k: float,
    f_red: float = 1.0,
    delta_u_tb: float | None = None,
) -> SeasonalResult:
    """Seasonal heating need of the building described by ``cfg``.

    Parameters
    ----------
    cfg
        A buem model configuration (``components``, ``A_ref``, ``h_room``,
        ``n_air_use``, ``n_air_infiltration``, glazing factors).
    climate
        Heating-season climate.
    theta_i
        Constant internal set-point [°C] (TABULA: 20).
    phi_int_w_m2
        Internal heat gains per reference floor area [W/m²] (TABULA: 3).
    c_m_wh_m2k
        Internal heat capacity per reference floor area [Wh/(m²K)]
        (TABULA's own unit; 45 for a medium construction).
    f_red
        Temperature-reduction factor for intermittent heating
        (TABULA ``F_red_htr1``); 1.0 for none.
    delta_u_tb
        Thermal-bridge surcharge [W/(m²K)] on every envelope element,
        weighted by its ``b_transmission`` as in buem's hourly model;
        ``None`` takes ``cfg['delta_U_tb']`` (0 if absent).
    """
    a_ref = float(cfg["A_ref"])
    h_tr = transmission_conductance(cfg)
    if delta_u_tb is None:
        delta_u_tb = float(cfg.get("delta_U_tb", 0.0) or 0.0)
    if delta_u_tb:
        b_area = 0.0
        for name, comp in cfg["components"].items():
            if name.lower() == "ventilation":
                continue
            for e in comp.get("elements", []):
                b_area += float(e["area"]) * float(e.get("b_transmission", comp.get("b_transmission", 1.0)))
        h_tr += delta_u_tb * b_area
    eta_rec = float(cfg.get("eta_ve_rec", 0.0) or 0.0)
    n_air = float(cfg["n_air_use"]) * (1.0 - eta_rec) + float(cfg["n_air_infiltration"])
    h_ve = TABULA_RHO_C_AIR * n_air * float(cfg["h_room"]) * a_ref

    d_hs = climate.heating_days
    q_ht = 0.024 * f_red * (h_tr + h_ve) * (theta_i - climate.theta_e) * d_hs
    q_sol = window_solar_gain(cfg, climate)
    q_int = 0.024 * phi_int_w_m2 * a_ref * d_hs
    gamma = (q_sol + q_int) / q_ht if q_ht > 0 else np.inf
    tau = c_m_wh_m2k * a_ref / (h_tr + h_ve)
    eta = gain_utilisation(gamma, tau) if np.isfinite(gamma) else 0.0
    q_h_nd = max(0.0, q_ht - eta * (q_sol + q_int))
    return SeasonalResult(
        q_ht=q_ht, q_sol=q_sol, q_int=q_int, gamma=float(gamma), tau_h=tau,
        eta=eta, q_h_nd=q_h_nd, h_tr_w_k=h_tr, h_ve_w_k=h_ve, a_ref=a_ref,
    )
