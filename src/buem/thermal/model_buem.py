from __future__ import annotations

import logging
import os
import shutil
from typing import Any, ClassVar

import cvxpy as cp
import numpy as np
import pandas as pd
import pvlib
from dotenv import load_dotenv
from scipy.sparse import coo_matrix, csr_matrix

from buem.config.validator import validate_cfg
from buem.thermal import dhw_cooking

logger = logging.getLogger(__name__)


class ModelBUEM:
    """
    ISO 13790 simplified hourly 5R1C building energy model.

    Computes annual heating and cooling demand at hourly resolution using a
    single-pass dead-band formulation solved as a Linear Programme (LP).

    Key aspects
    -----------
    - **Physics**: 5R1C thermal network (air / surface / mass nodes) with
      ISO 13790 §C.2 gain distribution (Schütz et al. 2017 Eqs. 20-22).
    - **Inputs**: Weather (TMY), structured building components (walls, roof,
      floor, windows, doors), occupancy profiles, internal/electrical gains.
    - **Solar gains**: Plane-of-array irradiance via pvlib (isotropic sky model);
      window transmittance and opaque effective collecting area per ISO 13790 §11.3.2.
    - **Solution methods** (``sim_model(method=...)``, ``cfg['solve_method']``):
      ``"iso"`` (default) applies the direct hour-by-hour procedure of
      ISO 13790 Annex C.4 (:mod:`buem.thermal.iso_hourly`) without
      optimisation; ``"lp"`` solves the year as one linear programme,
      min Σ|Q_HC| subject to the node equations and the comfort band
      (CLARABEL, OSQP fallback), and is kept for verification and for window
      ventilation. The dead band has a single causal solution, so both return
      the same loads; ``"iso"`` is several times faster.
    - **Network details** (ISO 13790): mass-to-exterior conductance
      H_tr,em = 1/(1/H_tr,op − 1/H_tr,ms) (§12.2.2), Crank–Nicolson mass-node
      integration (Eq. C.4; ``cfg['mass_scheme']``), comfort band applied to
      the air or the operative temperature (``cfg['comfort_control']``).
    - **MILP path** (experimental): Binary-variable formulation separating
      Q_heat / Q_cool via CBC / GLPK / PuLP.
    - **Periodicity**: the LP closes the year into a cycle (the mass state
      after the last hour is the state before the first); the direct method
      reaches the same state by repeating the year until it no longer
      changes, as EN ISO 13790 prescribes, so no initial mass temperature
      is assumed.
    """
    CONST: ClassVar[dict[str, float]] = {
        # specific heat transfer coefficient between internal air and surface [kW/m²K]
        # ISO 13790 §7.2.2.2, h_is = 3.45 W/m²K
        "h_is": 3.45 / 1000,
        # non-dimensional ratio: total internal surface area / effective floor area
        # ISO 13790 §7.2.2.2, λ_at = 4.5
        "lambda_at": 4.5,
        # specific heat transfer coefficient thermal mass–surface [kW/m²K]
        # ISO 13790 §12.2.2, h_ms = 9.1 W/m²K
        "h_ms": 9.1 / 1000,
        # Exterior surface thermal resistance [m²K/kW], ISO 6946 Table 1.
        # R_se = 0.04 m²K/W = 40 m²K/kW (1 W = 0.001 kW  →  R [m²K/kW] = R [m²K/W] / 0.001 = R × 1000).
        # Used with h_r [kW/m²K] to compute window sky correction:
        #   thermal_rad_win [kW] = H_win [kW/K] × R_se [m²K/kW] × h_r [kW/m²K] × ΔT_sky [K]
        "R_se": 40.0,  # m²K/kW  (R_se = 0.04 m²K/W converted to kW-consistent units)
        # ASHRAE 140 : 2011, Table 5.3, page 18 (infrared emittance) (unused --> look at h_r)
        "epsilon": 0.9,
        # external specific radiative heat transfer [kW/m^2/K] (ISO 13790, Schuetz et al. 2017, 2.3.4)
        "h_r": 0.9 * 5.0 / 1000.0,
        # ASHRAE 140 : 2011, Table 5.3, page 18 (absorption opaque comps) - Netherlands typical light surfaces
        "alpha": 0.35,  # Realistic for Netherlands light-colored building surfaces
        # average difference external air temperature and sky temperature
        "delta_T_sky": 11.0,  # K
        # density air
        "rho_air": 1.2,  # kg/m^3
        # heat capacity air
        "C_air": 1.006,  # kJ/kg/K
        }

    def __init__(self, cfg: dict, maxLoad: float | None = None):
        """
        Initialise the model and declare cross-method attributes.

        Parameters
        ----------
        cfg : dict
            Building configuration.  Required top-level keys include
            ``'weather'`` (DataFrame with DNI/DHI/GHI/T), ``'components'``
            (structured wall/roof/floor/window/door definitions with U-values
            and element areas), ``'A_ref'``, ``'h_room'``, ``'thermalClass'``,
            ``'c_m'``, ``'comfortT_lb'``, ``'comfortT_ub'`` (each a scalar or a
            ``pd.Series`` aligned with ``'weather'``'s index, for schedule-driven
            setpoints), ``'Q_ig'``, ``'elecLoad'``, ``'occ_nothome'``, ``'occ_sleeping'``,
            ``'n_air_infiltration'``, ``'n_air_use'``, solar/shading factors,
            and geographic coordinates (``'latitude'``, ``'longitude'``).
        maxLoad : float, optional
            Override for maximum heating system capacity [kW].
            If *None*, computed from :meth:`calcDesignHeatLoad`.
        """
        self.cfg = cfg
        self.maxLoad = maxLoad

        # time series index
        self.times = self.cfg["weather"].index

        # irradiance per surface element (DataFrame indexed by time, cols = element ids)
        self._irrad_surf = pd.DataFrame(index=self.times)

        # component tree and per-component parameters
        # component_elements: dict[component] -> list[element dicts {id, area, azimuth, tilt, ...}]
        self.component_elements: dict[str, list[dict]] = {}
        # component-level U (same for all elements)
        self.bU: dict[str, Any] = {}
        # component conductance [kW/K] aggregated over elements (Original state)
        self.bH: dict[str, dict[str, float]] = {}
        # window element list (shortcut)
        self.windows: list[dict] = []

        # 5R1C thermal parameters (initialized later in _init5R1C)
        self.bA_f = None
        self.bA_m = None
        self.bH_ms = None
        self.bC_m = None
        self.bA_tot = None
        self.bH_is = None
        self.bT_comf_lb = None
        self.bT_comf_ub = None

        # profiles (internal gains, occupancy, solar gains created in _init5R1C)
        self.profiles: dict[str, Any] = {}
        self.profilesEval: dict[str, Any] = {}

        # results containers
        self.static_results: dict[str, Any] = {}
        self.detailedResults = pd.DataFrame(index=self.times)

        # solver/runtime bookkeeping
        self.components = ["Walls", "Roof", "Floor", "Windows", "Ventilation"]
        self.hasTypPeriods = False
        self.ventControl = bool(self.cfg.get("ventControl", False))

    # -------- utilities --------
    def _cfg_float(self, key, required=True):
        """Return ``cfg[key]`` as a float.  Raises ``ValueError`` if *required*
        and the key is missing or unconvertible."""
        if key not in self.cfg:
            if required:
                raise ValueError(f"Required configuration key '{key}' missing from cfg")
            else:
                raise KeyError(f"Configuration key '{key}' not found")

        v = self.cfg[key]
        try:
            return float(v)
        except (TypeError, ValueError) as e:
            # allow Series/array -> take mean as fallback ONLY if explicitly a Series
            if hasattr(v, 'mean'):
                try:
                    return float(v.mean())
                except (TypeError, ValueError):
                    raise ValueError(f"Cannot convert cfg['{key}'] to float: {v}, error: {e}")
            else:
                raise ValueError(f"Cannot convert cfg['{key}'] to float: {v}, error: {e}")

    # -------- parameter parsing --------
    def _initPara(self):
        """Ensure ``self.profiles`` and ``self.profilesEval`` dicts exist."""
        if not hasattr(self, "profiles"):
            self.profiles = {}
        if not hasattr(self, "profilesEval"):
            self.profilesEval = {}

    def _initEnvelop(self):
        """
        Parse ``cfg['components']`` and compute per-component conductances.

        Populates
        ---------
        self.component_elements : dict[str, list[dict]]
            Element dicts (id, area, azimuth, tilt, …) keyed by component name.
        self.bU : dict[str, float | None]
            Component-level U-value [W/m²K], or *None* when per-element U was used.
        self.bH : dict[str, dict[str, float]]
            Aggregated conductance ``bH[comp]['Original']`` [kW/K].
            Ventilation conductance is derived from ``n_air_infiltration``,
            ``n_air_use``, ``A_ref``, ``h_room``, and air properties.

        Falls back to legacy ``A_<Comp>`` / ``U_<Comp>`` keys when the
        structured ``components`` dict is absent.

        Raises
        ------
        ValueError
            If required components, U-values, or areas are missing or invalid.
        """
        comps = self.cfg.get("components")

        # If components missing or not a dict -> attempt legacy fallback (A_<Comp> keys)
        if not isinstance(comps, dict) or not comps:
            constructed = {}
            had_any = False
            for comp in ("Walls", "Roof", "Floor", "Windows", "Doors"):
                elems = []
                i = 1
                while True:
                    keyn = f"A_{comp}_{i}"
                    if keyn in self.cfg:
                        had_any = True
                        elems.append({"id": f"{comp}_{i}", "area": float(self.cfg[keyn])})
                        i += 1
                    else:
                        break
                if not elems and f"A_{comp}" in self.cfg:
                    had_any = True
                    area_val = float(self.cfg[f"A_{comp}"])
                    elems.append({"id": f"{comp}_1", "area": area_val})
                if elems:
                    # keep U as-is (may be None) and let the same processing logic handle it
                    constructed[comp] = {"U": self.cfg.get(f"U_{comp}"), "elements": elems}

            if had_any:
                # adopt constructed components for backward compatibility
                comps = constructed
                self.cfg["components"] = constructed
            else:
                # No structured components and no legacy area keys -> fail early
                raise ValueError("Configuration missing 'components' tree and no legacy A_<Comp> keys found.")

        # Now 'comps' is a dict (either originally provided or constructed)
        self.component_elements = {}
        self.bU = {}
        self.bH = {}

        for comp_name, comp_data in comps.items():
            if not isinstance(comp_data, dict):
                raise TypeError(f"components.{comp_name} must be an object")

            # Ventilation is not a physical surface with U-values per element;
            # its aggregated conductance is computed from infiltration rates below.
            # Skip area/U validation for ventilation components.
            if comp_name.lower() == "ventilation":
                self.component_elements[comp_name] = []  # no surface elements
                self.bU[comp_name] = None
                # ensure a placeholder so other code won't KeyError; H_ve is set later
                self.bH.setdefault(comp_name, {})
                continue

            elems = comp_data.get("elements", [])
            if not isinstance(elems, list):
                raise TypeError(f"components.{comp_name}.elements must be a list")
            parsed = []
            for e in elems:
                if "area" not in e:
                    raise ValueError(
                        f"components.{comp_name}: element {e.get('id', 'unknown')} is missing required 'area' field."
                    )
                parsed.append({
                    "id": e.get("id"),
                    "area": float(e["area"]),
                    "azimuth": float(e["azimuth"]) if e.get("azimuth") is not None else None,
                    "tilt": float(e["tilt"]) if e.get("tilt") is not None else None,
                    **{k: v for k, v in e.items() if k not in ("id", "area", "azimuth", "tilt")}
                })
            self.component_elements[comp_name] = parsed

            # Aggregated conductance: prefer component-level U, otherwise require per-element U
            b_trans = float(comp_data.get("b_transmission")) if "b_transmission" in comp_data else 1.0

            u_val = comp_data.get("U")
            if u_val is None:
                # No component-level U provided -> require per-element U for all elements
                if parsed and all(e.get("U") is not None for e in parsed):
                    total_conductance = 0.0
                    for e in parsed:
                        if "U" not in e or "area" not in e:
                            raise ValueError(f"Element {e.get('id', 'unknown')} in {comp_name} missing U or area")
                        try:
                            e_b = float(e.get("b_transmission", b_trans))
                            total_conductance += float(e["U"]) * float(e["area"]) * e_b
                        except (TypeError, ValueError):
                            eid = e.get('id', 'unknown')
                            raise ValueError(
                                f"components.{comp_name}.elements contains "
                                f"invalid U or area for element {eid}"
                            )
                    # store None to indicate per-element U was used; bH uses computed conductance (kW/K)
                    self.bU[comp_name] = None
                    self.bH[comp_name] = {"Original": total_conductance / 1000.0}
                else:
                    # neither component-level U nor all elements have per-element U -> fail early
                    raise ValueError(
                        f"components.{comp_name} missing component U and not all elements provide per-element U. "
                        "Provide 'U' at the component level or 'U' for every element."
                    )
            else:
                try:
                    self.bU[comp_name] = float(u_val)
                except (TypeError, ValueError):
                    raise ValueError(f"components.{comp_name}.U invalid: {u_val}")
                # Each element keeps its own temperature-adjustment factor
                # (e.g. b_tr = 0.5 for a ground floor); the component-level
                # factor only fills in for elements that carry none.
                b_area = sum(
                    float(e["area"]) * float(e.get("b_transmission", b_trans)) for e in parsed
                )
                self.bH[comp_name] = {"Original": self.bU[comp_name] * b_area / 1000.0}

        # build helper lists and windows element list
        self.walls = [e["id"] for e in self.component_elements.get("Walls", [])]
        self.roofs = [e["id"] for e in self.component_elements.get("Roof", [])]
        self.floors = [e["id"] for e in self.component_elements.get("Floor", [])]
        self.windows = self.component_elements.get("Windows", [])

        if logger.isEnabledFor(logging.DEBUG):
            for comp_name, elements in self.component_elements.items():
                if not elements:
                    continue
                total_area = sum(float(e["area"]) for e in elements if "area" in e and e["area"] is not None)
                logger.debug("%s: %d elements, total area %.1f m2", comp_name, len(elements), total_area)
                for e in elements[:3]:
                    area_val = float(e["area"]) if "area" in e and e["area"] is not None else 0
                    logger.debug(
                        "  - %s: %.1f m2, az %s, tilt %s",
                        e.get("id", "unknown"), area_val,
                        e.get("azimuth", "default"), e.get("tilt", "default"),
                    )
                if len(elements) > 3:
                    logger.debug("  ... and %d more", len(elements) - 3)

        # Thermal bridges as a surcharge on every envelope element's U-value
        # (TABULA, EN ISO 13789): H_tb = dU_tb * sum(b_tr * A). Kept as its own
        # conductance; it belongs to the opaque part of the network.
        delta_u_tb = float(self.cfg.get("delta_U_tb", 0.0) or 0.0)
        if delta_u_tb < 0:
            raise ValueError(f"delta_U_tb cannot be negative, got {delta_u_tb}")
        if delta_u_tb > 0:
            b_area = 0.0
            for comp_name, elems in self.component_elements.items():
                comp_b = comps[comp_name].get("b_transmission", 1.0) if comp_name in comps else 1.0
                for e in elems:
                    b_area += float(e["area"]) * float(e.get("b_transmission", comp_b))
            self.bH["ThermalBridges"] = {"Original": delta_u_tb * b_area / 1000.0}

        # ventilation aggregated conductance (kW/K) - NO DEFAULTS, strict validation
        if "A_ref" not in self.cfg:
            raise ValueError("A_ref (reference floor area) missing from configuration")
        A_ref = self._cfg_float("A_ref", required=True)
        if A_ref <= 0:
            raise ValueError(f"A_ref must be > 0, got: {A_ref}")

        if "h_room" not in self.cfg:
            raise ValueError("h_room (room height) missing from configuration")
        h_room = self._cfg_float("h_room", required=True)
        # Upper bound covers non-residential spaces (warehouses, sports halls,
        # industrial halls) as well as residential room heights, not just the latter.
        if h_room <= 0 or h_room > 20.0:
            raise ValueError(f"h_room ({h_room}) must be between 0 and 20.0 meters")

        rho_air = self.CONST["rho_air"]
        C_air = self.CONST["C_air"]

        if "n_air_infiltration" not in self.cfg:
            raise ValueError("n_air_infiltration missing from configuration")
        if "n_air_use" not in self.cfg:
            raise ValueError("n_air_use missing from configuration")

        n_air_inf = self._cfg_float("n_air_infiltration", required=True)
        n_air_use = self._cfg_float("n_air_use", required=True)

        if n_air_inf < 0 or n_air_use < 0:
            raise ValueError(f"Air change rates cannot be negative: inf={n_air_inf}, use={n_air_use}")
        if (n_air_inf + n_air_use) > 10.0:
            logger.warning("Very high air change rate: %.2f /h", n_air_inf + n_air_use)

        # Heat recovery acts on the use-related (mechanical) air change only
        # (TABULA; EN ISO 13790 §9.3).
        eta_rec = float(self.cfg.get("eta_ve_rec", 0.0) or 0.0)
        if not 0.0 <= eta_rec < 1.0:
            raise ValueError(f"eta_ve_rec must be in [0, 1), got {eta_rec}")
        H_ve = A_ref * h_room * rho_air * C_air * (n_air_inf + n_air_use * (1.0 - eta_rec)) / 3600.0
        self.bH.setdefault("Ventilation", {})["Original"] = H_ve

        # Optional summer window ventilation (night flushing): the largest
        # *extra* conductance opening windows can add. 0 (default) = off,
        # and the LP is then exactly the one without it. See sim_model.
        n_window = float(self.cfg.get("n_air_window_max", 0.0) or 0.0)
        if n_window < 0:
            raise ValueError(f"n_air_window_max cannot be negative, got {n_window}")
        self.bH_window_max = A_ref * h_room * rho_air * C_air * n_window / 3600.0

    def _resolve_opaque_element_u(self, comp_name: str, e: dict) -> float:
        """U-value [W/m²K] to use for one opaque element's own solar-gain
        term (Walls/Doors/Roof; Windows use ``g_gl``, not U, so this
        doesn't apply there).

        Mirrors the same two-mode handling ``_initEnvelop`` already uses
        for the H/conductance calc: prefer the component-level U
        (``self.bU[comp_name]``) when one was provided; when it's
        ``None`` (``_initEnvelop``'s documented sentinel for "per-element
        U was used instead" -- e.g. a component mixing exposed and party
        walls, where no single value could represent both), fall back to
        this element's own ``U``. Without this fallback, a component-
        level-U-less component crashed here with ``TypeError`` (``None``
        used as a numeric multiplier) even though ``_initEnvelop`` had
        already validated and used each element's own U correctly a few
        lines earlier for H -- see CHANGELOG.md.
        """
        comp_u = self.bU.get(comp_name)
        if comp_u is not None:
            return comp_u
        eid = e.get("id", "unknown")
        if e.get("U") is None:
            raise ValueError(
                f"components.{comp_name}: element {eid} has no per-element "
                "U and no component-level U is set -- cannot compute solar "
                "gain for this element."
            )
        return float(e["U"])

    # -------- network options --------
    #: Mass-node integration schemes, see :mod:`buem.thermal.iso_hourly`.
    MASS_SCHEMES: ClassVar[tuple[str, ...]] = ("euler", "cn")
    #: Weight of the air temperature in the controlled temperature; the
    #: remainder is the surface (mean radiant) temperature. ISO 13790
    #: Eq. C.11 defines the operative temperature as 0.3 air + 0.7 surface.
    CONTROL_AIR_WEIGHT: ClassVar[dict[str, float]] = {"air": 1.0, "operative": 0.3}

    SKY_RADIATION_MODES = ("iso", "windows_only")

    def _sky_radiation_mode(self) -> str:
        """``cfg['sky_radiation']``: ``"iso"`` (default) applies ISO 13790
        §11.3.5 thermal radiation to the sky to every exterior window, wall,
        door and roof with its form factor; ``"windows_only"`` applies it to
        windows alone without a form factor (the earlier formulation)."""
        mode = str(self.cfg.get("sky_radiation") or "iso").lower()
        if mode not in self.SKY_RADIATION_MODES:
            raise ValueError(f"sky_radiation must be one of {self.SKY_RADIATION_MODES}, got {mode!r}")
        return mode

    def _mass_scheme(self) -> str:
        """Mass-node integration scheme, ``cfg['mass_scheme']``."""
        scheme = str(self.cfg.get("mass_scheme", "cn")).lower()
        if scheme not in self.MASS_SCHEMES:
            raise ValueError(f"mass_scheme must be one of {self.MASS_SCHEMES}, got {scheme!r}")
        return scheme

    def _control_air_weight(self) -> float:
        """Air-temperature weight of the temperature held within the comfort
        band, from ``cfg['comfort_control']`` (``"air"`` or ``"operative"``).

        Comfort standards (EN 16798-1) state set-points as operative
        temperatures; controlling the air node alone lets cold envelope
        surfaces lower the mean radiant temperature unnoticed.
        """
        mode = str(self.cfg.get("comfort_control", "air")).lower()
        if mode not in self.CONTROL_AIR_WEIGHT:
            raise ValueError(
                f"comfort_control must be one of {tuple(self.CONTROL_AIR_WEIGHT)}, got {mode!r}"
            )
        return self.CONTROL_AIR_WEIGHT[mode]

    def _mass_exterior_conductance(self, H_op: float) -> float:
        """Conductance between the mass node and the exterior, H_tr,em [kW/K].

        ISO 13790 §12.2.2 (Eq. 63) splits the opaque transmission
        conductance H_tr,op into two conductances in series, mass-to-surface
        H_tr,ms = h_ms A_m and mass-to-exterior
        H_tr,em = 1 / (1/H_tr,op - 1/H_tr,ms), so that the surface-to-exterior
        path through the mass reproduces H_tr,op. ``cfg['h_tr_em_method'] =
        "direct"`` instead uses H_tr,em = H_tr,op, which makes that path
        smaller than H_tr,op.
        """
        method = str(self.cfg.get("h_tr_em_method", "iso")).lower()
        if method == "direct" or H_op <= 0.0:
            return H_op
        if method != "iso":
            raise ValueError(f"h_tr_em_method must be 'iso' or 'direct', got {method!r}")
        H_ms = self.bH_ms
        if H_ms is None:
            raise RuntimeError("bH_ms must be set before computing H_tr,em.")
        if H_op >= H_ms:
            logger.warning(
                "Opaque conductance %.4f kW/K is not below the mass-surface "
                "conductance %.4f kW/K; using H_tr,em = H_tr,op.", H_op, H_ms,
            )
            return H_op
        return 1.0 / (1.0 / H_op - 1.0 / H_ms)

    # -------- 5R1C & solar --------
    def _init5R1C(self):
        """
        Compute ISO 13790 5R1C thermal network parameters and build solar gain
        profiles.

        Derived quantities stored on *self*:

        - ``bA_f``  – heated floor area [m²] (= A_ref)
        - ``bA_m``  – effective mass area [m²] (= A_ref × f_a(thermalClass))
        - ``bH_ms`` – mass–surface conductance [kW/K] (= A_m × h_ms)
        - ``bC_m``  – internal heat capacity [kWh/K] (= A_ref × c_m / 3600)
        - ``bA_tot``– total internal surface area [m²] (= A_ref × λ_at)
        - ``bH_is`` – surface–air conductance [kW/K] (= A_tot × h_is)
        - ``bT_comf_lb / bT_comf_ub`` – dead-band comfort bounds [°C], length-n
          arrays (broadcast from a scalar, or taken directly from a per-timestep
          ``pd.Series`` in ``cfg``)

        Solar gain profiles stored in ``self.profiles``:

        - ``bQ_sol_Windows``  – window solar gains [kW] (incl. sky radiation correction)
        - ``bQ_sol_Walls``    – wall + door opaque solar gains [kW]
        - ``bQ_sol_Roof``     – roof opaque solar gains [kW]
        - ``bQ_sol_Floor``    – zero by design (floor faces down)
        - ``bQ_sol_Opaque``   – walls + roof + floor combined [kW]

        Window gains use ``g_gl × (1−F_f) × F_w × POA``.
        Opaque gains use ISO 13790 §11.3.2: ``A_sol = α × R_se × U × A``.
        POA irradiance is computed via pvlib (isotropic sky model) in
        :meth:`_calcRadiation`.
        """
        # store constants reference
        self.bConst = self.CONST

        # thermal capacity class lookup (ISO 13790 table): only f_a factor needed now
        # c_m is explicitly provided in cfg (default 175 kJ/m²K = medium class midpoint)
        bClass_f_a = {"very light": 2.5, "light": 2.5, "medium": 2.5, "heavy": 3.0, "very heavy": 3.5}

        # Heated floor area and basic derived thermal params - NO DEFAULTS
        if "A_ref" not in self.cfg:
            raise ValueError("A_ref (reference floor area) required in configuration")
        A_ref = self.cfg["A_ref"]
        if A_ref is None or float(A_ref) <= 0:
            raise ValueError(f"A_ref (reference floor area) must be > 0, got: {A_ref}")
        self.bA_f = float(A_ref)

        thermalClass = self.cfg.get("thermalClass")
        if thermalClass is None:
            raise ValueError("thermalClass must be specified (very light, light, medium, heavy, very heavy)")
        if thermalClass not in bClass_f_a:
            raise ValueError(f"Invalid thermalClass '{thermalClass}'. Must be one of: {list(bClass_f_a.keys())}")

        self.bA_m = self.bA_f * bClass_f_a[thermalClass]
        self.bH_ms = self.bA_m * self.bConst["h_ms"]

        # specific heat c_m [kJ/m²K] → internal heat capacity [kWh/K]
        if "c_m" not in self.cfg:
            raise ValueError("c_m (specific thermal capacity, kJ/m²K) must be present in cfg")
        self.bC_m = self.bA_f * float(self.cfg["c_m"]) / 3600.0

        # internal surface area and surface-air conductance
        self.bA_tot = self.bA_f * self.bConst["lambda_at"]
        self.bH_is = self.bA_tot * self.bConst["h_is"]

        # comfort bounds - must be provided, no defaults.
        # Accepted as either a scalar (applied to every timestep, as before) or a
        # pd.Series aligned with cfg['weather'].index -- lets a building express a
        # real occupied/unoccupied setpoint schedule (e.g. a school closed nights,
        # weekends, and summer) instead of only the annual F_red_htr scalar, which
        # was designed for residential night-setback. Normalized to a length-n
        # array immediately so every downstream consumer (LP/MILP constraints,
        # big-M bounds, T_set) needs no further scalar/array branching.
        if "comfortT_lb" not in self.cfg:
            raise ValueError("comfortT_lb (lower comfort temperature) must be specified")
        if "comfortT_ub" not in self.cfg:
            raise ValueError("comfortT_ub (upper comfort temperature) must be specified")

        comfortT_lb_raw = self.cfg["comfortT_lb"]
        comfortT_ub_raw = self.cfg["comfortT_ub"]

        if comfortT_lb_raw is None or comfortT_ub_raw is None:
            raise ValueError("comfortT_lb and comfortT_ub must be specified for thermal simulation")

        n_steps = len(self.times)

        def _to_comfort_array(value: Any, name: str) -> np.ndarray:
            if isinstance(value, pd.Series):
                if len(value) != n_steps:
                    raise ValueError(
                        f"{name} series length ({len(value)}) must match the weather "
                        f"timeseries length ({n_steps})"
                    )
                return value.to_numpy(dtype=float)
            return np.full(n_steps, float(value))

        comfortT_lb = _to_comfort_array(comfortT_lb_raw, "comfortT_lb")
        comfortT_ub = _to_comfort_array(comfortT_ub_raw, "comfortT_ub")

        if np.any(comfortT_lb >= comfortT_ub):
            raise ValueError("comfortT_lb must be < comfortT_ub at every timestep")
        # Sanity range covers non-residential setpoints (frost-protection-only
        # unheated/lightly-conditioned industrial space) as well as residential
        # comfort, not just the latter.
        if np.any(comfortT_lb < 5) or np.any(comfortT_ub > 35):
            raise ValueError(
                "Comfort temperatures unreasonable: "
                f"lb range=[{comfortT_lb.min()}, {comfortT_lb.max()}], "
                f"ub range=[{comfortT_ub.min()}, {comfortT_ub.max()}]"
            )

        self.bT_comf_lb = comfortT_lb
        self.bT_comf_ub = comfortT_ub

        # Build surface azimuth/tilt dicts from component elements (element ids as keys)
        surf_az = {}
        surf_tilt = {}
        for elems in self.component_elements.values():
            for e in elems:
                eid = e.get("id", None)
                if eid is None:
                    continue
                if "azimuth" in e and e["azimuth"] is not None:
                    surf_az[eid] = float(e["azimuth"])
                if "tilt" in e and e["tilt"] is not None:
                    surf_tilt[eid] = float(e["tilt"])

        # compute POA irradiance per element (populates self._irrad_surf in kW/m2)
        self._calcRadiation(surf_az, surf_tilt)

        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("POA calculated for %d surfaces", len(self._irrad_surf.columns))
            for col in self._irrad_surf.columns[:5]:
                logger.debug(
                    "  %s: max %.3f kW/m2, mean %.3f kW/m2",
                    col, self._irrad_surf[col].max(), self._irrad_surf[col].mean(),
                )
            if len(self._irrad_surf.columns) > 5:
                logger.debug("  ... and %d more surfaces", len(self._irrad_surf.columns) - 5)

        # Build solar gain profiles (kW time series arrays)
        # WINDOWS: each window element may reference a surface (surface field) or be its own surface
        if "g_gl_n_Window" not in self.cfg:
            raise ValueError("g_gl_n_Window (window solar transmittance) must be specified")
        g_gl_default = self.cfg["g_gl_n_Window"]
        if float(g_gl_default) <= 0 or float(g_gl_default) > 1:
            raise ValueError(f"g_gl_n_Window ({g_gl_default}) must be between 0 and 1")

        self.g_gl = float(g_gl_default)

        # Shading and window factors - NO DEFAULTS, must be provided
        if "F_sh_vert" not in self.cfg:
            raise ValueError("F_sh_vert (vertical shading factor) must be specified")
        if "F_sh_hor" not in self.cfg:
            raise ValueError("F_sh_hor (horizontal shading factor) must be specified")
        if "F_w" not in self.cfg:
            raise ValueError("F_w (reduction factor for non-perpendicular solar incidence on glazing) must be specified")
        if "F_f" not in self.cfg:
            raise ValueError("F_f (window frame area fraction) must be specified")

        self.F_sh_vert = float(self.cfg["F_sh_vert"])
        self.F_sh_hor = float(self.cfg["F_sh_hor"])
        self.F_w = float(self.cfg["F_w"])
        self.F_f = float(self.cfg["F_f"])
        # alpha (absorptance) from constants - NO get() with defaults
        if "alpha" not in self.bConst:
            raise ValueError("Solar absorptance 'alpha' missing from CONST")
        alpha = float(self.bConst["alpha"])

        # windows: POA (kW/m2) * area (m2) * g * fractions -> kW
        win_list = []
        for w in self.windows:
            wid = w.get("id", None)
            if "area" not in w:
                raise ValueError(f"Window element {wid} missing area specification")
            area = float(w["area"])

            # window may reference a parent surface (e.g., "surface": "Wall_1")
            surf_ref = w.get("surface", wid)
            if surf_ref in self._irrad_surf.columns:
                poa = self._irrad_surf[surf_ref].values  # kW/m2
            elif wid in self._irrad_surf.columns:
                poa = self._irrad_surf[wid].values
            else:
                # NO FALLBACK! If POA data missing, that's an error
                raise ValueError(
                    f"POA irradiance data missing for window {wid}"
                    f" (surface: {surf_ref}). Check _calcRadiation."
                )

            gwin = float(w["g_gl"]) if "g_gl" in w else self.g_gl
            # External shading by obstacles (ISO 13790 eq. 43, F_sh,ob):
            # the same factor the opaque terms below already apply --
            # F_sh_vert for facade glazing, F_sh_hor for roof/horizontal
            # glazing (tilt below 45 deg, or the TABULA skylight element).
            tilt = w.get("tilt")
            is_horizontal = (tilt is not None and float(tilt) < 45.0) or wid == "win_horizontal"
            f_sh = self.F_sh_hor if is_horizontal else self.F_sh_vert
            # Q [kW] = area * g_gl * irr * fraction factors - small thermal sky term handled below
            qwin = poa * area * gwin * (1.0 - self.F_f) * self.F_w * f_sh
            win_list.append(qwin)

        if not win_list:
            # A configured-but-empty Windows component is physically valid
            # for a building with zero exposed walls (nowhere to
            # synthesize a window onto) -- zero solar gain, not an error.
            # Consistent with the H_windows=0.0 fallback a few lines below
            # (already handled the "no windows" case for conductance) and
            # with Floor's own "explicitly zero, no solar exposure"
            # treatment further down this method.
            self.profiles["bQ_sol_Windows"] = np.zeros(len(self.times))
        else:
            self.profiles["bQ_sol_Windows"] = np.sum(np.vstack(win_list), axis=0)

        # Window thermal conductance - NO DEFAULTS!
        if "Windows" not in self.bH or "Original" not in self.bH["Windows"]:
            if self.windows:  # Only error if we actually have windows
                raise ValueError("Window conductance H_windows not calculated but windows are present")
            H_windows = 0.0  # No windows = no conductance
        else:
            H_windows = self.bH["Windows"]["Original"]
        # Thermal radiation to the sky, ISO 13790 §11.3.5:
        #   Φ_r,k = F_r,k × R_se × U_k × A_k × h_r × Δθ_er
        # with form factor F_r = 0.5 for vertical and 1 for horizontal surfaces.
        sky_iso = self._sky_radiation_mode() == "iso"
        sky_k = self.bConst["R_se"] * self.bConst["h_r"] * self.bConst["delta_T_sky"]  # per kW/K
        if sky_iso and self.windows:
            a_hor = a_all = 0.0
            for e in self.component_elements.get("Windows", []):
                a = float(e.get("area", 0.0))
                tilt = e.get("tilt")
                if (tilt is not None and float(tilt) < 45.0) or e.get("id") == "win_horizontal":
                    a_hor += a
                a_all += a
            f_r_win = (0.5 * (a_all - a_hor) + a_hor) / a_all if a_all > 0 else 0.5
        else:
            f_r_win = 1.0
        thermal_rad_win = H_windows * sky_k * f_r_win
        self.profiles["bQ_sol_Windows"] = self.profiles["bQ_sol_Windows"] - float(thermal_rad_win)

        # OPAQUE: Walls, Doors, and Roof — each uses its own component U-value.
        # ISO 13790 §11.3.2 effective solar collecting area of opaque component k:
        #   A_sol,k = α_sol × R_se × U_k × A_k
        # where R_se = 0.04 m²K/W (ISO 6946 exterior surface resistance).
        # Only the fraction R_se × U ≈ 4–7% of absorbed POA enters the building as gain;
        # the remainder leaves from the outer surface by convection.  Without this factor
        # opaque gains are ~15x too large, dominating the cooling load.
        R_se_SI = 0.04  # m²K/W — ISO 6946 Table 1 exterior surface resistance

        wall_q = []
        for e in self.component_elements.get("Walls", []):
            eid = e.get("id", None)
            if "area" not in e:
                raise ValueError(f"Wall element {eid} missing area specification")
            area = float(e["area"])
            if eid in self._irrad_surf.columns:
                poa = self._irrad_surf[eid].values
            else:
                raise ValueError(f"POA irradiance data missing for opaque element {eid}. Check _calcRadiation output.")
            U_wall_SI = self._resolve_opaque_element_u("Walls", e)
            wall_q.append(area * alpha * R_se_SI * U_wall_SI * self.F_sh_vert * poa
                          - (0.5 * sky_k * U_wall_SI * area / 1000.0 if sky_iso else 0.0))

        # Doors are separate from walls so each uses its own U-value
        for e in self.component_elements.get("Doors", []):
            eid = e.get("id", None)
            if "area" not in e:
                raise ValueError(f"Door element {eid} missing area specification")
            area = float(e["area"])
            if eid in self._irrad_surf.columns:
                poa = self._irrad_surf[eid].values
            else:
                raise ValueError(f"POA irradiance data missing for door element {eid}. Check _calcRadiation output.")
            U_door_SI = self._resolve_opaque_element_u("Doors", e)
            wall_q.append(area * alpha * R_se_SI * U_door_SI * self.F_sh_vert * poa
                          - (0.5 * sky_k * U_door_SI * area / 1000.0 if sky_iso else 0.0))

        if not wall_q:
            raise ValueError("No wall/door elements found but walls are configured. Check wall element definitions.")
        self.profiles["bQ_sol_Walls"] = np.sum(np.vstack(wall_q), axis=0)

        roof_q = []
        for e in self.component_elements.get("Roof", []):
            eid = e.get("id", None)
            if "area" not in e:
                raise ValueError(f"Roof element {eid} missing area specification")
            area = float(e["area"])
            if eid in self._irrad_surf.columns:
                poa = self._irrad_surf[eid].values
            else:
                raise ValueError(f"POA irradiance data missing for roof {eid}. Check _calcRadiation output.")
            U_roof_element_SI = self._resolve_opaque_element_u("Roof", e)
            f_r = 1.0 if (e.get("tilt") is None or float(e.get("tilt")) < 45.0) else 0.5
            roof_q.append(area * alpha * R_se_SI * U_roof_element_SI * self.F_sh_hor * poa
                          - (f_r * sky_k * U_roof_element_SI * area / 1000.0 if sky_iso else 0.0))
        if not roof_q:
            raise ValueError("No roof elements found but roofs are configured. Check roof element definitions.")
        self.profiles["bQ_sol_Roof"] = np.sum(np.vstack(roof_q), axis=0)

        # Floor solar gains should be explicitly zero (no solar exposure)
        self.profiles["bQ_sol_Floor"] = np.zeros(len(self.times))  # floor solar gains are zero by design
        self.profiles["bQ_sol_Opaque"] = (
            self.profiles["bQ_sol_Walls"]
            + self.profiles["bQ_sol_Roof"]
            + self.profiles["bQ_sol_Floor"]
        )

        # provide debug sums (kWh per timestep is kW * 1h)
        total_window_solar = self.profiles["bQ_sol_Windows"].sum()
        total_opaque_solar = self.profiles["bQ_sol_Opaque"].sum()
        total_wall_solar = self.profiles["bQ_sol_Walls"].sum()
        total_roof_solar = self.profiles["bQ_sol_Roof"].sum()

        logger.debug(
            "Annual solar gains (kWh): windows %.1f, walls %.1f, roof %.1f, opaque total %.1f;"
            " peak windows %.2f kW, peak opaque %.2f kW",
            total_window_solar, total_wall_solar, total_roof_solar, total_opaque_solar,
            self.profiles["bQ_sol_Windows"].max(), self.profiles["bQ_sol_Opaque"].max(),
        )

    def _calcRadiation(self, surf_az: dict, surf_tilt: dict):
        """
        Compute plane-of-array (POA) irradiance for every building surface
        element using pvlib's isotropic sky diffuse model.

        Parameters
        ----------
        surf_az : dict[str, float]
            Element-id → surface azimuth [°] (pvlib convention: 0=N, 180=S).
        surf_tilt : dict[str, float]
            Element-id → surface tilt [°] (0=horizontal-up, 90=vertical).

        Side effects
        ------------
        Populates ``self._irrad_surf`` (DataFrame, cols = element ids,
        values = POA global irradiance in **kW/m²**).

        Notes
        -----
        - Floor elements receive 0 (downward-facing, no solar exposure).
        - Weather series are consumed exactly as supplied: no clipping,
          masking, or range adjustment happens anywhere in this module.
          Weather is the responsibility of its own source -- the
          ``weather`` package for fetched data, and
          ``geojson_validator`` for caller-supplied profiles, which
          range-checks them at the request boundary where a caller can
          still act on the feedback.
        """
        # compute solar position and helpers - NO DEFAULTS for coordinates
        if "latitude" not in self.cfg:
            raise ValueError("Latitude must be specified in configuration for solar calculations")
        if "longitude" not in self.cfg:
            raise ValueError("Longitude must be specified in configuration for solar calculations")

        latitude = float(self.cfg["latitude"])
        longitude = float(self.cfg["longitude"])

        if not (-90 <= latitude <= 90):
            raise ValueError(f"Latitude {latitude} out of valid range [-90, 90]")
        if not (-180 <= longitude <= 180):
            raise ValueError(f"Longitude {longitude} out of valid range [-180, 180]")

        solpos = pvlib.solarposition.get_solarposition(
            self.cfg["weather"].index,
            latitude,
            longitude,
        )
        AM = pvlib.atmosphere.get_relative_airmass(solpos["apparent_zenith"])
        dni_extra = pvlib.irradiance.get_extra_radiation(self.cfg["weather"].index.dayofyear)

        # ensure weather contains DNI/DHI/GHI (pvlib needs them)
        required_weather = ["DNI", "DHI", "GHI", "T"]
        missing = [k for k in required_weather if k not in self.cfg["weather"]]
        if missing:
            available = list(self.cfg['weather'].columns)
            raise RuntimeError(
                f"Weather must include {missing} series for POA"
                f" calculations. Available: {available}"
            )

        weather_data = self.cfg["weather"]

        columns: dict[str, np.ndarray] = {}
        # Openings share their wall's exact orientation, so plane-of-array
        # irradiance is computed once per distinct (tilt, azimuth).
        poa_by_orientation: dict[tuple[float, float], np.ndarray] = {}
        for comp, elems in self.component_elements.items():
            for e in elems:
                eid = e.get("id")
                if eid is None:
                    continue
                # Floor faces downward — no direct solar gains; skip POA calculation
                if comp == "Floor":
                    columns[eid] = np.zeros(len(self.times))
                    continue

                # pvlib surface_tilt convention: 0=horizontal-up, 90=vertical, 180=horizontal-down
                # Elements MUST specify tilt in pvlib convention — no silent defaults allowed
                if e.get("tilt") is not None:
                    tilt = float(e["tilt"])
                elif eid in surf_tilt:
                    tilt = float(surf_tilt[eid])
                else:
                    raise ValueError(
                        f"Tilt not specified for element '{eid}' in component '{comp}'. "
                        "Provide 'tilt' in pvlib convention (0=horizontal-up, 90=vertical, 180=horizontal-down)."
                    )

                # Resolve azimuth precedence: element -> surf_az dict -> default (180° south)
                if "azimuth" in e and e["azimuth"] is not None:
                    az = float(e["azimuth"])
                elif eid in surf_az:
                    az = float(surf_az[eid])
                else:
                    # NO DEFAULT azimuth! Must be specified
                    raise ValueError(f"Azimuth not specified for element {eid} and no default available")

                key = (float(tilt), float(az))
                if key in poa_by_orientation:
                    columns[eid] = poa_by_orientation[key]
                    continue
                # Use isotropic sky diffuse model: physically bounded at all sun angles
                # ISO 13790 uses isotropic assumption for opaque + window gains
                # Perez/haydavies blow up at low elevation angles (winter Netherlands) due to DNI/cos(zenith) ratio
                total = pvlib.irradiance.get_total_irradiance(
                    surface_tilt=float(tilt),
                    surface_azimuth=float(az),
                    solar_zenith=solpos["apparent_zenith"],
                    solar_azimuth=solpos["azimuth"],
                    dni=weather_data["DNI"],
                    ghi=weather_data["GHI"],
                    dhi=weather_data["DHI"],
                    dni_extra=dni_extra,
                    airmass=AM,
                    model="isotropic",
                )
                # store POA in kW/m2
                poa = (total["poa_global"].fillna(0) / 1000.0).to_numpy()
                poa_by_orientation[key] = poa
                columns[eid] = poa
        df = pd.DataFrame(columns, index=self.times)
        self._irrad_surf = df
        return df

    # -------- design load --------
    def calcDesignHeatLoad(self) -> float:
        """
        Approximate steady-state design heating load [kW].

        EN 12831-1 form without heating-up allowance:
        ``H_tot * (theta_int,design - theta_e,design)``, with the design indoor
        temperature :attr:`DESIGN_INDOOR_T` and the design outdoor temperature
        ``cfg['design_T_min']`` (TABULA ``Theta_e``; :attr:`DEFAULT_DESIGN_T_MIN`
        if absent). Used for the optional ``maxLoad`` bound and MILP sizing only.
        """
        # ensure envelope parsed
        if not self.bH:
            self._initEnvelop()
        H_tot = sum(self.bH[c].get("Original", 0.0) for c in self.bH if "Original" in self.bH[c])
        theta_e = float(self.cfg.get("design_T_min", self.DEFAULT_DESIGN_T_MIN))
        return H_tot * (self.DESIGN_INDOOR_T - theta_e)

    #: Design indoor temperature [degC] of the design heat load (EN 12831-1,
    #: residential rooms).
    DESIGN_INDOOR_T = 20.0
    #: Design outdoor temperature [degC] when the configuration gives none.
    DEFAULT_DESIGN_T_MIN = -12.0

    def _addPara(self):
        """
        Initialise all parameters, envelope, 5R1C network, solar profiles, and
        sizing (``maxLoad``).  Also computes big-M bounds for legacy MILP
        formulations.

        Calls :meth:`_initPara`, :meth:`_initEnvelop`, :meth:`_init5R1C`,
        and :meth:`calcDesignHeatLoad`.
        """

        self._initPara()
        self._initEnvelop()
        self._init5R1C()

        # sizing
        if self.maxLoad is None:
            self.bMaxLoad = self.calcDesignHeatLoad()
            self.maxLoad = self.bMaxLoad
        else:
            self.bMaxLoad = self.maxLoad

        # Prepare basic profiles references for other code paths - NO DEFAULTS, must be provided
        if "Q_ig" not in self.cfg:
            raise ValueError("Q_ig (internal gains profile) must be provided in configuration")
        if "occ_nothome" not in self.cfg:
            raise ValueError("occ_nothome (occupancy away profile) must be provided in configuration")
        if "occ_sleeping" not in self.cfg:
            raise ValueError("occ_sleeping (sleeping occupancy profile) must be provided in configuration")

        self.profiles["bQ_ig"] = self.cfg["Q_ig"]
        self.profiles["occ_nothome"] = self.cfg["occ_nothome"]
        self.profiles["occ_sleeping"] = self.cfg["occ_sleeping"]

        # compute big-M bounds for aggregated heat flows (for compatibility)
        self.bM_q = {}
        self.bm_q = {}
        for comp, d in self.bH.items():
            self.bM_q[comp] = {}
            self.bm_q[comp] = {}
            for state, H_val in d.items():
                # conservative bounds based on comfort temps and weather extremes.
                # bT_comf_ub/lb may vary by timestep -- use the widest excursion
                # across the whole array to keep these legacy big-M bounds conservative.
                high = (float(np.max(self.bT_comf_ub)) - (self.cfg["weather"]["T"].min() - 10)) * H_val
                low = (float(np.min(self.bT_comf_lb)) - (self.cfg["weather"]["T"].max() + 10)) * H_val
                self.bM_q[comp][state] = high
                self.bm_q[comp][state] = low

    def _addVariables(self):
        """Declare placeholder dicts for per-timestep variable containers
        (temperatures, heat flows). These are **not** solver decision variables;
        they are populated during post-processing or by legacy code paths."""

        self.bQ_comp = {}  # per-component heat flow [kW]

        # auxiliary variable for thermal mass surface heat flow (legacy)
        self.bP_X = {}

        # temperature dicts (legacy per-timestep containers)
        self.bT_m = {}   # thermal mass node [°C]
        self.bT_air = {}  # air node [°C]
        self.bT_s = {}   # surface node [°C]

        # heat-flow dicts (legacy per-timestep containers)
        self.bQ_ia = {}  # convective gains to air node [kW]
        self.bQ_m = {}   # radiative gains to mass node [kW]
        self.bQ_st = {}  # radiative gains to surface node [kW]

        # ventilation
        self.bQ_ve = {}  # ventilation heat flow [kW]

    def scaleHeatLoad(self, scale=1):
        """
        Multiply original U-values and air-change rates by *scale*.

        On first call the current values are saved; subsequent calls re-scale
        from those saved originals so that ``scaleHeatLoad(1)`` always restores
        the initial state.
        """
        if not hasattr(self, "_orig_U_Values"):
            self._orig_U_Values = {}
            # capture legacy U_* keys
            for key in self.cfg:
                if str(key).startswith("U_"):
                    self._orig_U_Values[key] = self.cfg[key]
            self._orig_U_Values["n_air_infiltration"] = self.cfg.get("n_air_infiltration", 0.0)
            self._orig_U_Values["n_air_use"] = self.cfg.get("n_air_use", 0.0)

        for key, val in self._orig_U_Values.items():
            self.cfg[key] = val * scale

    # -------- constraints & solver --------
    def _addConstraints(self):
        """
        Build the 5R1C physics equality-constraint system for all timesteps.

        Variable layout (n = number of hourly timesteps, typically 8760)::

            x = [T_air(0…n-1), T_m(0…n-1), T_sur(0…n-1), Q_HC(0…n-1)]

        Three equality constraints per timestep (total 3n rows, 4n columns):

        1. **Air-node balance** (Schütz Eq. 22)::

               (H_is + H_ve) T_air − H_is T_sur − Q_HC = φ_ia + H_ve T_e

        2. **Surface-node balance** (Schütz Eq. 21)::

               (H_is + H_ms + H_win) T_sur − H_is T_air − H_ms T_m
                   = φ_st + H_win T_e

        3. **Mass-node forward-Euler dynamics** (Schütz Eq. 20)::

               (C_m/Δt) T_m(i+1) + (−C_m/Δt + H_ms + H_tr_em) T_m(i)
                   − H_ms T_sur(i) = H_tr_em T_e(i) + φ_m(i)

           with wrap-around ``T_m(n−1) → T_m(0)`` for annual periodicity.

        Gain distribution follows ISO 13790 §C.2::

            φ_ia = 0.5 × φ_int                          (convective → air)
            φ_st = f_st × (0.5 × φ_int + φ_sol)       (radiative → surface)
            φ_m  = f_Am × (0.5 × φ_int + φ_sol)       (radiative → mass)

        Comfort bounds ``T_lb ≤ T_air ≤ T_ub`` are applied as LP variable
        bounds in :meth:`sim_model`, not here.

        Returns
        -------
        A_eq : scipy.sparse matrix (3n × 4n)
        b_eq : ndarray (3n,)
        milp_meta : dict
            Compact parameter bundle forwarded to :meth:`_build_and_solve_milp`
            when ``use_milp=True``.
        """
        n = len(self.timeIndex)
        self.n_vars = 4 * n  # [T_air, T_m, T_sur, Q_HC] per timestep
        return self._addConstraints_sequential()

    def _addConstraints_sequential(self):
        """Assemble the 3n × 4n sparse equality system row by row.

        Called by :meth:`_addConstraints`.  See its docstring for the full
        equation reference.  Returns ``(A_eq, b_eq, milp_meta)``.

        Internal gains
        --------------
        ``Q_ia = Q_ig + elecLoad``, where ``Q_ig`` (occupant metabolic
        and equipment-related heat, kW) and ``elecLoad`` (electricity
        load, kW) are both supplied via ``cfg`` already scaled by
        real-time occupant presence — the upstream generator (see
        ``occupancy.core.buem_adapter.to_buem_profiles``) computes
        ``Q_ig`` directly from present/active occupant counts, so it is
        zero whenever the building is unoccupied. ``cfg['occ_nothome']``/
        ``cfg['occ_sleeping']`` are still required inputs (validated in
        :meth:`_addPara`) but are not used to rescale ``Q_ia`` here,
        avoiding a redundant presence discount on an already
        presence-scaled quantity.
        """
        n = len(self.timeIndex)

        # Aggregated conductances from self.bH['Original'].
        # Required components raise if missing; optional (Windows, Doors) default to 0.
        for _req in ("Walls", "Roof", "Floor", "Ventilation"):
            if _req not in self.bH or "Original" not in self.bH[_req]:
                raise ValueError(
                    f"{_req} conductance not found in self.bH. "
                    "Check that the component is present in cfg['components'] and that "
                    "_initEnvelop ran successfully."
                )
        H_walls = self.bH["Walls"]["Original"]
        H_roofs = self.bH["Roof"]["Original"]
        H_floors = self.bH["Floor"]["Original"]
        H_ve = self.bH["Ventilation"]["Original"]
        # Windows and Doors are optional:
        H_windows = self.bH["Windows"]["Original"] if "Windows" in self.bH and "Original" in self.bH["Windows"] else 0.0
        H_doors = (
            self.bH["Doors"]["Original"]
            if "Doors" in self.bH and "Original" in self.bH["Doors"]
            else 0.0
        )
        H_tb = self.bH.get("ThermalBridges", {}).get("Original", 0.0)

        # ISO 13790 §13.2.2: intermittent heating reduction factor.
        # Reduces transmission conductances to account for night/absence setback
        # not explicitly modelled by the hourly comfort bounds.
        # TABULA F_red_htr1: 0.95 (AB/MFH) or 0.90 (SFH/TH); default 1.0 = no reduction.
        F_red = float(self.cfg.get("F_red_htr", 1.0))
        if not (0.0 < F_red <= 1.0):
            raise ValueError(f"F_red_htr must be in (0, 1], got {F_red}")
        H_walls *= F_red
        H_roofs *= F_red
        H_floors *= F_red
        H_windows *= F_red
        H_doors *= F_red
        H_tb *= F_red

        # Total transmission conductance and opaque-only mass-node conductance.
        H_tot = H_ve + H_walls + H_roofs + H_floors + H_windows + H_doors + H_tb
        H_op = H_walls + H_roofs + H_floors + H_doors + H_tb
        H_tr_em = self._mass_exterior_conductance(H_op)
        logger.debug(
            "H_tot=%.4f kW/K, H_op=%.4f, H_tr_em=%.4f kW/K (mass node), H_ve=%.4f, H_windows=%.4f",
            H_tot, H_op, H_tr_em, H_ve, H_windows,
        )

        # Validate minimum transmission conductance
        if H_tot <= 0.001:  # Less than 1 W/K is unrealistic
            raise ValueError(
                f"Total transmission conductance too low: {H_tot:.6f} kW/K."
                " Check building envelope definition."
            )

        # mass–surface and surface–air conductances
        C_m = self.bC_m
        H_ms = self.bH_ms
        # H_is must have been set by _init5R1C
        if not hasattr(self, "bH_is") or self.bH_is is None:
            raise ValueError("H_is conductance not calculated. Call _init5R1C first.")
        H_is = self.bH_is

        step = self.stepSize
        scheme = self._mass_scheme()

        # ISO 13790 §C.2 gain distribution fractions
        # f_Am: fraction of radiative gains absorbed by thermal mass
        # f_w:  fraction of radiative gains lost directly through windows
        # f_st: remainder reaching internal surfaces
        f_Am = self.bA_m / self.bA_tot
        f_w = H_windows / (self.bConst["h_ms"] * self.bA_tot)  # h_ms in kW/m²K
        f_st = max(0.0, 1.0 - f_Am - f_w)
        logger.debug("ISO 13790 §C.2 gain fractions: f_Am=%.3f, f_st=%.3f, f_w=%.4f", f_Am, f_st, f_w)

        # use precomputed solar profiles from _init5R1C - NO FALLBACKS
        if (
            "bQ_sol_Windows" not in self.profiles
            or "bQ_sol_Opaque" not in self.profiles
            or "bQ_ig" not in self.profiles
        ):
            raise ValueError("Solar/internal gain profiles not initialised. _init5R1C must run first.")
        Q_win_profile = np.asarray(self.profiles["bQ_sol_Windows"])
        Q_opaque_profile = np.asarray(self.profiles["bQ_sol_Opaque"])
        if "occ_nothome" not in self.profiles or "occ_sleeping" not in self.profiles:
            raise ValueError("Occupancy profiles not set in self.profiles. Call sim_model or _addPara first.")

        # Per-timestep node gains (also forwarded in milp_meta).
        # Internal gains: occupant metabolic/equipment heat plus electrical
        # load, both already scaled by real-time occupant presence upstream
        # (see class docstring); no further presence discount is applied.
        if "elecLoad" not in self.cfg:
            raise ValueError("elecLoad (electricity load profile) must be provided in configuration")
        phi_int = (np.asarray(self.profiles["bQ_ig"], dtype=float)
                   + np.asarray(self.cfg["elecLoad"], dtype=float))
        T_e_prof = self.profiles.get("T_e")
        if isinstance(T_e_prof, dict):
            T_e_list = np.array([T_e_prof[k] for k in self.timeIndex], dtype=float)
        else:
            T_e_list = np.asarray(self.cfg["weather"]["T"], dtype=float)
        phi_sol = Q_win_profile + Q_opaque_profile
        if not (len(phi_int) == len(T_e_list) == len(phi_sol) == n):
            raise ValueError("Gain, weather and time-index lengths differ.")

        # ISO 13790 §C.2 gain distribution (Schütz et al. 2017 Eqs. 20-22)
        Q_air_list = 0.5 * phi_int                          # convective -> air node
        Q_surface_list = f_st * (0.5 * phi_int + phi_sol)   # radiative -> surface node
        Q_mass_list = f_Am * (0.5 * phi_int + phi_sol)      # radiative -> mass node

        # Equality system, three rows per timestep i (air 3i, surface 3i+1,
        # mass 3i+2) over x = [T_air, T_m, T_sur, Q_HC]:
        # 1) Air node (Schütz Eq. 22):
        #    (H_is + H_ve) T_air - H_is T_sur - Q_HC = φ_ia + H_ve T_e
        # 2) Surface node (Schütz Eq. 21):
        #    (H_is + H_ms + H_win) T_sur - H_is T_air - H_ms T̄_m = φ_st + H_win T_e
        # 3) Mass node, annual-periodic (index arithmetic mod n):
        #    euler: T_m(i) is the state at the start of hour i and T̄_m = T_m(i);
        #      C_m/Δt (T_m(i+1) - T_m(i)) = φ_m + H_ms (T_sur(i) - T_m(i)) + H_em (T_e(i) - T_m(i))
        #    cn (ISO 13790 Eq. C.4): T_m(i) is the state at the end of hour i and
        #      T̄_m = (T_m(i-1) + T_m(i)) / 2;
        #      C_m/Δt (T_m(i) - T_m(i-1)) = φ_m + H_ms (T_sur(i) - T̄_m) + H_em (T_e(i) - T̄_m)
        # The wrap-around closes the year into a cycle, so no initial mass
        # temperature has to be assumed.
        i = np.arange(n)
        ra, rs, rm = 3 * i, 3 * i + 1, 3 * i + 2
        col_air, col_m, col_sur, col_q = i, n + i, 2 * n + i, 3 * n + i
        c_dt = C_m / step
        ones = np.ones(n)
        rows = [ra, ra, ra, rs, rs, rm]
        cols = [col_air, col_sur, col_q, col_sur, col_air, col_sur]
        vals = [(H_is + H_ve) * ones, -H_is * ones, -ones,
                (H_is + H_ms + H_windows) * ones, -H_is * ones, -H_ms * ones]
        if scheme == "cn":
            col_m_prev = n + (i - 1) % n
            half = 0.5 * (H_ms + H_tr_em)
            rows += [rs, rs, rm, rm]
            cols += [col_m, col_m_prev, col_m, col_m_prev]
            vals += [-0.5 * H_ms * ones, -0.5 * H_ms * ones,
                     (c_dt + half) * ones, (-c_dt + half) * ones]
        else:
            col_m_next = n + (i + 1) % n
            rows += [rs, rm, rm]
            cols += [col_m, col_m_next, col_m]
            vals += [-H_ms * ones, c_dt * ones, (-c_dt + H_ms + H_tr_em) * ones]
        A_eq = coo_matrix(
            (np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
            shape=(3 * n, self.n_vars),
        ).tocsr()
        b_eq = np.empty(3 * n)
        b_eq[ra] = Q_air_list + H_ve * T_e_list
        b_eq[rs] = Q_surface_list + H_windows * T_e_list
        b_eq[rm] = H_tr_em * T_e_list + Q_mass_list

        # milp_meta: parameter bundle forwarded to _build_and_solve_milp.
        # Previously swallowed any failure here into a made-up design=1000.0
        # with no log/warning, silently masking the real error rather than
        # surfacing it -- see CHANGELOG.md. By the time this runs,
        # validate_cfg()/_initEnvelop()/_init5R1C() have already succeeded
        # earlier in the same sim_model() call, so this is not expected to
        # fire in practice -- if it ever does, that itself is worth
        # knowing about, not hiding.
        try:
            design = max(1.0, float(self.calcDesignHeatLoad()))
        except (TypeError, ValueError, KeyError) as exc:
            logger.warning(
                "calcDesignHeatLoad() failed while building MILP big-M "
                "bounds: %s", exc,
            )
            raise ValueError(
                f"Could not compute design heat load for MILP big-M bounds: {exc}"
            ) from exc
        # The bound must exceed any hourly load, including the reheat after a
        # setback, so it spans the widest indoor-outdoor difference of the
        # period (with a factor 3 for the transient through the mass).
        temp_range = max(
            0.1,
            float(np.max(self.bT_comf_ub)) - float(np.min(T_e_list)),
            float(np.max(T_e_list)) - float(np.min(self.bT_comf_lb)),
        )
        peak_gain = np.abs(Q_air_list) + np.abs(Q_surface_list) + np.abs(Q_mass_list)
        M_array = np.maximum(max(100.0, 2.0 * design), 3.0 * H_tot * temp_range + 2.0 * peak_gain)

        milp_meta = {
            "n": n,
            "H_is": H_is,
            "H_ms": H_ms,
            "H_windows": H_windows,
            "H_ve": H_ve,
            "H_tot": H_tot,
            "H_tr_em": H_tr_em,
            "H_op": H_op,
            "scheme": scheme,
            "C_m": C_m,
            "step": step,
            "Q_air": Q_air_list,
            "Q_surface": Q_surface_list,
            "Q_mass": Q_mass_list,
            "T_e": T_e_list,
            "M_array": M_array,
        }

        return A_eq, b_eq, milp_meta

    def _ensure_milp_solver(self):
        """
        Discover an available MILP solver for :meth:`_build_and_solve_milp`.

        Returns
        -------
        (cvxpy_solver | None, cbc_exe_path | None, glpsol_path | None)
            If cvxpy exposes a MILP-capable solver (CBC or GLPK_MI) the first
            element is its ``cp.*`` constant.  Otherwise ``None`` and the caller
            falls back to PuLP with the discovered executable paths.

        Side effects
        ------------
        - Loads ``.env`` variables (``BUEM_CBC_EXE``, ``BUEM_CBC_DIR``).
        - Prepends vendor/softwares directories to ``PATH``.
        """
        pkg_dir = os.path.dirname(__file__)
        # search for .env up to a few levels and load it (python-dotenv)
        cur = os.path.abspath(os.path.join(pkg_dir, ".."))
        found_env = None
        for _ in range(5):
            env_path = os.path.join(cur, ".env")
            if os.path.isfile(env_path):
                found_env = env_path
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        if found_env:
            try:
                load_dotenv(found_env, override=False)
                logger.debug("[MILP] Loaded .env: %s", found_env)
            except (OSError, ValueError):
                logger.warning("[MILP] python-dotenv failed to load .env (continuing)")

        def clean_path(p):
            if p is None:
                return None
            s = str(p).strip()
            if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
                s = s[1:-1]
            s = os.path.expandvars(os.path.expanduser(s))
            return os.path.abspath(s)

        cbc_exe_env = clean_path(os.environ.get("BUEM_CBC_EXE"))
        cbc_dir_env = clean_path(os.environ.get("BUEM_CBC_DIR"))

        # candidate dirs (vendor / softwares / env-specified)
        vendor_candidates = [
            os.path.normpath(os.path.join(pkg_dir, "..", "vendors", "cbc")),
            os.path.normpath(os.path.join(pkg_dir, "..", "vendors", "cbc", "bin")),
            os.path.normpath(os.path.join(pkg_dir, "..", "softwares")),
            os.path.normpath(os.path.join(pkg_dir, "..", "softwares", "bin")),
        ]
        if cbc_exe_env:
            vendor_candidates.insert(0, os.path.dirname(cbc_exe_env))
        if cbc_dir_env:
            vendor_candidates.insert(0, cbc_dir_env)

        added_dirs = []
        for d in vendor_candidates:
            if not d:
                continue
            dabs = os.path.abspath(d)
            if os.path.isdir(dabs) and dabs not in os.environ.get("PATH", ""):
                os.environ["PATH"] = dabs + os.pathsep + os.environ.get("PATH", "")
                added_dirs.append(dabs)

        logger.debug("[MILP] Env BUEM_CBC_EXE=%s, BUEM_CBC_DIR=%s", cbc_exe_env, cbc_dir_env)
        if added_dirs:
            logger.debug("[MILP] Added to PATH: %s", added_dirs)

        # locate executables
        cbc_path = (
            shutil.which("cbc")
            or shutil.which("cbc.exe")
            or (cbc_exe_env if cbc_exe_env and os.path.isfile(cbc_exe_env) else None)
        )
        glpsol_path = shutil.which("glpsol") or shutil.which("glpk.exe")

        logger.debug("[MILP] shutil.which -> cbc: %s, glpsol: %s", cbc_path, glpsol_path)
        logger.debug("[MILP] cvxpy.installed_solvers(): %s", cp.installed_solvers())

        # Prefer a MILP-capable solver that cvxpy drives directly. HiGHS ships
        # with cvxpy's own dependencies, so it is normally present.
        installed = cp.installed_solvers()
        for name in ("HIGHS", "GUROBI", "CBC", "GLPK_MI", "SCIP"):
            if name in installed:
                return getattr(cp, name), cbc_path, glpsol_path

        # otherwise return None and discovered executable paths for external solver usage
        return None, cbc_path, glpsol_path

    def _build_and_solve_milp(self, A_eq, b_eq, milp_meta):
        """
        Build and solve the MILP formulation (experimental).

        Uses the same network equations as the LP and the direct solve (the
        equality system ``A_eq x = b_eq`` over ``x = [T_air, T_m, T_sur,
        Q_HC]`` from :meth:`_addConstraints`, so every mass scheme and
        comfort-control mode is supported), and splits the delivered power
        into ``Q_HC = Q_heat - Q_cool`` with ``Q_heat, Q_cool >= 0``. A binary
        indicator ``y`` and big-M bounds forbid heating and cooling in the
        same hour. Objective: ``min sum(Q_heat + Q_cool)``. With a dead band
        the optimum already has one of the two at zero, so the binaries only
        make that explicit; the loads equal those of the LP.

        Uses a MILP solver available to cvxpy (HiGHS, Gurobi, CBC, GLPK_MI or
        SCIP); otherwise falls back to PuLP with an external CBC executable.

        Parameters
        ----------
        A_eq, b_eq
            Network equality system from :meth:`_addConstraints`.
        milp_meta : dict
            Parameter bundle from :meth:`_addConstraints`; ``n``,
            ``scheme`` and the big-M values ``M_array`` are used here.
        """
        n = int(milp_meta["n"])
        M_array = np.asarray(milp_meta["M_array"], dtype=float)
        w_air = self._control_air_weight()
        lb = np.asarray(self.bT_comf_lb, dtype=float)
        ub = np.asarray(self.bT_comf_ub, dtype=float)

        solver_enum, cbc_path, _glpsol_path = self._ensure_milp_solver()

        if solver_enum is not None:
            x = cp.Variable(4 * n)
            q_heat = cp.Variable(n, nonneg=True)
            q_cool = cp.Variable(n, nonneg=True)
            y = cp.Variable(n, boolean=True)
            t_ctrl = w_air * x[0:n] + (1.0 - w_air) * x[2*n:3*n]
            constraints = [
                A_eq @ x == b_eq,
                x[3*n:4*n] == q_heat - q_cool,
                t_ctrl >= lb,
                t_ctrl <= ub,
                q_heat <= cp.multiply(M_array, y),
                q_cool <= cp.multiply(M_array, 1 - y),
            ]
            prob = cp.Problem(cp.Minimize(cp.sum(q_heat + q_cool)), constraints)
            prob.solve(solver=solver_enum, verbose=False)
            if prob.status not in ["optimal", "optimal_inaccurate"]:
                raise RuntimeError(f"MILP solve failed (status={prob.status})")
            x_val = np.asarray(x.value, dtype=float)
        else:
            x_val = self._solve_milp_pulp(A_eq, b_eq, n, M_array, w_air, lb, ub, cbc_path)

        self.T_air = x_val[0:n]
        self.T_m = x_val[n:2*n]
        if milp_meta["scheme"] == "cn":
            # T_m holds end-of-hour states; report the hourly mean node value.
            self.T_m = 0.5 * (self.T_m + np.roll(self.T_m, 1))
        self.T_sur = x_val[2*n:3*n]
        self.Q_HC = x_val[3*n:4*n].copy()
        self.Q_HC[np.abs(self.Q_HC) < 1e-3] = 0.0
        self.heating_load = np.maximum(0.0, self.Q_HC)
        self.cooling_load = np.minimum(0.0, self.Q_HC)
        self.window_vent_load = np.zeros(n)

        self._readResults()

    @staticmethod
    def _solve_milp_pulp(A_eq, b_eq, n, M_array, w_air, lb, ub, cbc_path):
        """Solve the MILP of :meth:`_build_and_solve_milp` with PuLP + CBC.

        Returns the solution vector ``x = [T_air, T_m, T_sur, Q_HC]``.
        """
        try:
            import pulp
        except ImportError:
            raise RuntimeError(
                "No cvxpy MILP solver available and PuLP"
                " not installed. Install pulp (pip install pulp)."
            )
        if not cbc_path:
            raise RuntimeError(
                "No CBC executable found and cvxpy has no MILP solver"
                " interface. Set BUEM_CBC_EXE in .env or install a"
                " cvxpy-supported solver."
            )

        prob = pulp.LpProblem("buem_milp", pulp.LpMinimize)
        x = [pulp.LpVariable(f"x_{j}", cat="Continuous") for j in range(4 * n)]
        q_heat = [pulp.LpVariable(f"Q_heat_{i}", lowBound=0) for i in range(n)]
        q_cool = [pulp.LpVariable(f"Q_cool_{i}", lowBound=0) for i in range(n)]
        y = [pulp.LpVariable(f"y_{i}", cat="Binary") for i in range(n)]

        A = csr_matrix(A_eq)
        for r in range(A.shape[0]):
            start, end = A.indptr[r], A.indptr[r + 1]
            prob += pulp.lpSum(
                float(v) * x[int(c)] for c, v in zip(A.indices[start:end], A.data[start:end], strict=True)
            ) == float(b_eq[r])
        for i in range(n):
            t_ctrl = w_air * x[i] + (1.0 - w_air) * x[2 * n + i]
            prob += x[3 * n + i] == q_heat[i] - q_cool[i]
            prob += t_ctrl >= float(lb[i])
            prob += t_ctrl <= float(ub[i])
            prob += q_heat[i] <= float(M_array[i]) * y[i]
            prob += q_cool[i] <= float(M_array[i]) * (1 - y[i])
        prob += pulp.lpSum(q_heat[i] + q_cool[i] for i in range(n))

        # PULP_CBC_CMD finds the executable on PATH (the CBC directory was
        # added there by _ensure_milp_solver).
        res = prob.solve(pulp.PULP_CBC_CMD(msg=False))
        status = pulp.LpStatus[res] if isinstance(res, int) else pulp.LpStatus.get(res, res)
        if status not in ("Optimal", "optimal"):
            raise RuntimeError(f"PuLP/CBC solve failed: status={status}")
        return np.array([v.value() for v in x], dtype=float)

    def prepare(self):
        """Validate the configuration and assemble the 5R1C network.

        Returns ``(A_eq, b_eq, meta)``: the annual-periodic equality system
        over ``x = [T_air, T_m, T_sur, Q_HC]`` and the network parameters and
        node gains (``meta``) that every solution method uses.
        """
        issues = validate_cfg(self.cfg)
        if issues:
            raise ValueError("Configuration validation failed: " + "; ".join(issues))

        self._initPara()
        self._initEnvelop()
        self._init5R1C()

        self.timeIndex = [(1, t) for t in range(len(self.times))]
        timediff = self.times[1] - self.times[0]
        self.stepSize = timediff.total_seconds() / 3600

        # Ensure occupancy/gain profiles are available
        for key in ("bQ_ig", "occ_nothome", "occ_sleeping"):
            if key not in self.profiles:
                cfg_key = key.replace("b", "", 1) if key.startswith("b") else key
                if cfg_key not in self.cfg:
                    raise ValueError(f"{cfg_key} profile missing from cfg")
                self.profiles[key] = self.cfg[cfg_key]
        if "T_e" not in self.profiles:
            self.profiles["T_e"] = self.cfg["weather"]["T"]

        # T_set: initial mass-node temperature (dead-band midpoint). A single
        # scalar regardless of whether bT_comf_lb/ub vary by timestep -- it only
        # seeds the periodic wrap-around's T_m(0), not a per-timestep bound.
        assert self.bT_comf_lb is not None and self.bT_comf_ub is not None
        self.T_set = float(np.mean((self.bT_comf_lb + self.bT_comf_ub) / 2.0))

        # Build 5R1C physics constraint matrix A_eq (3*n x 4*n)
        return self._addConstraints()

    def sim_model(self, use_milp: bool = False, method: str | None = None,
                  initial: str | float = "periodic", warmup_hours: int = 0):
        """
        Run the ISO 13790 dead-band simulation.

        ``method`` (default ``cfg['solve_method']``, else ``"iso"``):

        - ``"iso"``: the direct hour-by-hour procedure of ISO 13790
          Annex C.4 (:mod:`buem.thermal.iso_hourly`), no optimisation.
          Window ventilation (``n_air_window_max > 0``) is formulated in the
          LP only, so such a run is solved with ``"lp"``.
        - ``"lp"``: the whole year as one linear programme (below).
          ``initial``/``warmup_hours`` select how the start-of-year mass
          temperature is obtained (default: repeated simulation of the year
          until it is periodic, the same state the LP's wrap-around imposes).
        - ``"milp"``: experimental, equivalent to ``use_milp=True``.

        Builds the 5R1C equality system via :meth:`_addConstraints` and solves
        a Linear Programme (LP) with an L1-norm objective::

            min  Σ |Q_HC(i)|          (total HVAC energy)
            s.t. A_eq · x = b_eq     (physics)
                 T_lb ≤ T_air ≤ T_ub  (dead-band comfort)

        The L1 norm is reformulated internally by cvxpy into a standard LP
        (auxiliary variables t_i ≥ ±Q_HC_i).  This produces **sparse**
        solutions: Q_HC = 0 whenever indoor temperature can remain within the
        comfort band passively — matching real thermostat dead-band behaviour.

        Solver priority: CLARABEL (interior-point) → OSQP (ADMM fallback).

        After solving, near-zero Q_HC values (|Q_HC| < 1 W) are snapped to
        exactly zero to eliminate solver numerical noise.

        Parameters
        ----------
        use_milp : bool, optional
            If *True*, delegates to :meth:`_build_and_solve_milp` instead of
            the LP path.  Default *False*.

        Side effects
        ------------
        Sets ``self.T_air``, ``self.T_m``, ``self.T_sur``, ``self.Q_HC``,
        ``self.heating_load``, ``self.cooling_load``, and populates
        ``self.detailedResults``.
        """
        A_eq, b_eq, milp_meta = self.prepare()

        H_window = float(getattr(self, "bH_window_max", 0.0))
        method = str(method or self.cfg.get("solve_method", "iso")).lower()
        if use_milp:
            method = "milp"
        if method not in ("lp", "iso", "milp"):
            raise ValueError(f"method must be 'lp', 'iso' or 'milp', got {method!r}")
        if method == "iso" and H_window > 0:
            # Window opening is a choice per hour, formulated in the LP only.
            logger.info("n_air_window_max > 0: window ventilation is solved with method='lp'.")
            method = "lp"
        if method != "iso" and self._power_limits() != (None, None):
            raise ValueError(
                "max_heating_power/max_cooling_power are applied by the direct "
                "solve only (method='iso', without window ventilation); the LP "
                "and MILP hold the comfort band as a hard constraint."
            )
        if method == "milp" and H_window > 0:
            raise ValueError(
                "n_air_window_max (window ventilation) is only implemented "
                "in the LP path; use method='lp' or set it to 0."
            )
        if method == "milp":
            return self._build_and_solve_milp(A_eq, b_eq, milp_meta)
        if method == "iso":
            return self._solve_iso(milp_meta, initial=initial, warmup_hours=warmup_hours)

        n = len(self.timeIndex)
        T_e_arr = np.asarray(milp_meta["T_e"], dtype=float)
        if H_window > 0:
            # Summer window ventilation, two passes. Pass 1 is the plain LP
            # (no windows). Windows are then available in every hour where
            # opening them can only cool: outdoor air at or below the lower
            # comfort bound, or at least WINDOW_MIN_DT_K below pass 1's
            # indoor temperature. See _solve_lp for the formulation.
            x_plain, _ = self._solve_lp(A_eq, b_eq, n, T_e_arr)
            self.Q_HC_no_window = x_plain[3*n:4*n].copy()
            eligible = (T_e_arr <= self.bT_comf_lb) | (
                x_plain[0:n] >= T_e_arr + self.WINDOW_MIN_DT_K
            )
            x_val, q_window = self._solve_lp(
                A_eq, b_eq, n, T_e_arr, H_window=H_window, eligible=eligible
            )
        else:
            x_val, q_window = self._solve_lp(A_eq, b_eq, n, T_e_arr)

        self.T_air = x_val[0:n]
        self.T_m = x_val[n:2*n]
        if milp_meta["scheme"] == "cn":
            # T_m holds end-of-hour states; report the hourly mean node value.
            self.T_m = 0.5 * (self.T_m + np.roll(self.T_m, 1))
        self.T_sur = x_val[2*n:3*n]
        self.Q_HC = x_val[3*n:4*n]

        # Snap near-zero Q_HC to exactly zero (numerical noise in dead-band hours)
        self.Q_HC[np.abs(self.Q_HC) < 1e-3] = 0.0  # |Q_HC| < 1 W → 0

        # Split net HVAC by sign: positive = heating, negative = cooling
        self.heating_load = np.maximum(0.0, self.Q_HC)
        self.cooling_load = np.minimum(0.0, self.Q_HC)
        # Heat removed by window ventilation [kW, >= 0]; zeros when off.
        if q_window is not None:
            self.window_vent_load = np.maximum(0.0, q_window)
            self.window_vent_load[self.window_vent_load < 1e-3] = 0.0
        else:
            self.window_vent_load = np.zeros(n)

        self._readResults()
        return

    # Window ventilation is offered in an hour only when the window-free
    # indoor temperature is at least this much above the outdoor air.
    WINDOW_MIN_DT_K = 1.0

    def _power_limits(self) -> tuple[float | None, float | None]:
        """Available heating and cooling power [kW] (ISO 13790 C.4.3).

        ``cfg['max_heating_power']``: a number [kW], ``"design"`` for the
        design heat load of :meth:`calcDesignHeatLoad`, or ``None``
        (default, unlimited). ``cfg['max_cooling_power']``: a number [kW] or
        ``None``. Unlimited power gives the energy need of EN ISO 13790; a
        limit makes the zone temperature leave the comfort band whenever the
        need exceeds it, e.g. during the reheat after a setback.
        """
        heat = self.cfg.get("max_heating_power")
        if isinstance(heat, str):
            if heat.lower() != "design":
                raise ValueError(f"max_heating_power must be a number, 'design' or None, got {heat!r}")
            heat = self.calcDesignHeatLoad()
        cool = self.cfg.get("max_cooling_power")
        heat = None if heat is None else float(heat)
        cool = None if cool is None else float(cool)
        for name, value in (("max_heating_power", heat), ("max_cooling_power", cool)):
            if value is not None and value < 0:
                raise ValueError(f"{name} must be >= 0, got {value}")
        return heat, cool

    def _solve_iso(self, meta: dict, *, initial: str | float = "periodic",
                   warmup_hours: int = 0) -> None:
        """Solve with the direct ISO 13790 Annex C.4 procedure.

        Uses the conductances and node gains assembled by
        :meth:`_addConstraints_sequential` (passed in ``meta``), so both
        solution methods share one network.
        """
        from buem.thermal.iso_hourly import Network5R1C, solve_hourly

        if self.bT_comf_lb is None or self.bT_comf_ub is None:
            raise RuntimeError("Comfort bounds must be set before solving.")
        net = Network5R1C(
            H_ve=meta["H_ve"], H_is=meta["H_is"], H_w=meta["H_windows"],
            H_ms=meta["H_ms"], H_em=meta["H_tr_em"], C_m=meta["C_m"], dt=meta["step"],
        )
        max_heating, max_cooling = self._power_limits()
        res = solve_hourly(
            net, meta["Q_air"], meta["Q_surface"], meta["Q_mass"], meta["T_e"],
            self.bT_comf_lb, self.bT_comf_ub,
            scheme=meta["scheme"],
            w_air=self._control_air_weight(),
            initial=initial,
            warmup_hours=warmup_hours,
            max_heating=max_heating,
            max_cooling=max_cooling,
        )
        self.iso_passes = res.passes
        self.T_air, self.T_sur, self.T_m = res.T_air, res.T_s, res.T_m
        self.Q_HC = res.Q_HC.copy()
        self.Q_HC[np.abs(self.Q_HC) < 1e-3] = 0.0
        self.heating_load = np.maximum(0.0, self.Q_HC)
        self.cooling_load = np.minimum(0.0, self.Q_HC)
        self.window_vent_load = np.zeros(len(self.Q_HC))
        self._readResults()

    def _solve_lp(self, A_eq, b_eq, n, T_e_arr, H_window=0.0, eligible=None):
        """Solve the ISO 13790 dead-band LP; returns ``(x, Q_window)``.

        Variables: ``x = [T_air, T_m, T_sur, Q_HC]`` (each length n).
        Equality: 3 physics equations per timestep. Bounds:
        ``comfortT_lb <= T_air <= comfortT_ub``. Objective: ``min sum|Q_HC|``
        (L1 norm, so Q_HC = 0 whenever the dead band holds passively).

        With ``H_window > 0``, window ventilation removes heat from the air
        node: ``Q_window(i) = H_w(i) * (T_air(i) - T_e(i))`` with the opening
        ``0 <= H_w(i) <= H_window`` chosen by the occupant. Written as
        ``0 <= Q_window <= H_window * (T_air - T_e)`` it is linear, and exact
        as long as T_air >= T_e, which the constraint itself enforces in
        the ``eligible`` hours (elsewhere Q_window = 0). Eligible hours are
        chosen so that holds without forcing anything (see sim_model);
        whether heating moved is kept in ``Q_HC_no_window`` for checking.
        A tiny penalty keeps windows shut when opening them saves nothing.
        """
        x = cp.Variable(4 * n)
        objective = cp.norm1(x[3*n:4*n])
        q_window = None
        physics = A_eq @ x == b_eq
        extra = []
        if H_window > 0:
            q_window = cp.Variable(n, nonneg=True)
            air_rows = csr_matrix(
                (np.ones(n), (3 * np.arange(n), np.arange(n))), shape=(3 * n, n)
            )
            physics = A_eq @ x + air_rows @ q_window == b_eq
            mask = np.asarray(eligible, dtype=float)
            extra.append(q_window <= cp.multiply(mask * H_window, x[0:n] - T_e_arr))
            objective = objective + 1e-3 * cp.sum(q_window)
        w_air = self._control_air_weight()
        T_ctrl = x[0:n] if w_air == 1.0 else w_air * x[0:n] + (1.0 - w_air) * x[2*n:3*n]
        constraints = [
            physics,
            T_ctrl >= self.bT_comf_lb,
            T_ctrl <= self.bT_comf_ub,
            *extra,
        ]
        prob = cp.Problem(cp.Minimize(objective), constraints)
        # ASCII-only: a non-cp1252 character here (e.g. U+2208 "element of")
        # raises UnicodeEncodeError and aborts the solve on a default Windows
        # console, which doesn't set stdout to UTF-8.
        logger.debug(
            "Solving LP: %d vars, A_eq %s, comfort lb in [%.1f,%.1f], ub in [%.1f,%.1f] degC",
            4 * n, A_eq.shape,
            self.bT_comf_lb.min(), self.bT_comf_lb.max(),
            self.bT_comf_ub.min(), self.bT_comf_ub.max(),
        )
        # Try CLARABEL (interior-point, high accuracy) first; fall back to OSQP
        try:
            prob.solve(solver=cp.CLARABEL, verbose=False)
            solver_used = "CLARABEL"
        except (cp.error.SolverError, ValueError):
            prob.solve(solver=cp.OSQP, eps_abs=1e-6, eps_rel=1e-6, max_iter=10000, verbose=False)
            solver_used = "OSQP"
        logger.debug("Solver: %s, status: %s", solver_used, prob.status)
        if prob.status not in ["optimal", "optimal_inaccurate"]:
            raise RuntimeError(
                f"LP solver failed (status={prob.status}, solver={solver_used}). "
                "Check building parameters (U-values, areas) and comfort bounds."
            )
        q = None if q_window is None else np.asarray(q_window.value)
        return np.asarray(x.value), q

    def _addDhwCooking(self):
        """
        Post-process domestic-hot-water / gas-cooking energy from
        occupancy's optional ``dhw_liters``/``cooking_active`` cfg keys.

        Additive alongside ``heating_load`` -- never fed into the 5R1C
        solve above (``_addConstraints_sequential``/``sim_model``'s LP has
        already run by the time this is called). See
        `buem.thermal.dhw_cooking` for the conversion method and its
        sourcing; this method is just the wiring.

        Both cfg keys are **optional**, unlike ``Q_ig``/``elecLoad``/
        ``occ_nothome``/``occ_sleeping`` -- a cfg without them (e.g. a
        service building, which occupancy's DHW model does not cover, or
        any caller/test built before this feature existed) sees no
        behavior change: ``self.dhw_kWh``/``self.cooking_gas_kWh`` simply
        stay ``None``.
        """
        self.dhw_kWh: pd.Series | None = None
        self.cooking_gas_kWh: pd.Series | None = None

        if self.cfg.get("include_dhw", True):
            # Prefer the per-fixture-priced series: occupancy resolves each
            # draw's fixture and they are delivered at different
            # temperatures, so pricing the blended total at one delta-T
            # misprices every draw but the one it matches. Falls back to
            # that blended conversion for a cfg carrying only liters.
            dhw_kwh = self.cfg.get("dhw_kwh")
            dhw_liters = self.cfg.get("dhw_liters")
            if isinstance(dhw_kwh, pd.Series):
                self.dhw_kWh = dhw_kwh.rename("dhw_kWh")
            elif isinstance(dhw_liters, pd.Series):
                self.dhw_kWh = dhw_cooking.dhw_energy_kwh(dhw_liters)

        # Carrier decides whether cooking is reported as its own (gas)
        # term at all. occupancy models cooking appliances electrically,
        # so an electrically-cooking household's cooking energy is already
        # inside elecLoad and reporting it again would double-count it in
        # any total-energy sum.
        carrier = str(self.cfg.get("cooking_carrier", "gas")).lower()
        if carrier == "gas":
            self.cooking_gas_kWh = self._cooking_energy_kwh()

    def _cooking_energy_kwh(self) -> pd.Series | None:
        """Hourly cooking energy, preferring occupancy's own per-appliance
        draws over a distributed annual figure.

        ``cooking_kwh`` comes from occupancy's stochastic model restricted
        to its kitchen appliances, so both the timing and the magnitude of
        each cooking event follow what that household actually owns and
        does. Where it is absent -- an older cfg, or a caller that supplies
        only the boolean ``cooking_active`` flag -- a per-household
        reference total is spread across the flagged hours instead, which
        keeps the timing real but not the magnitude.

        Neither path depends on ``self.heating_load``: deriving cooking
        from simulated heating, as an earlier convention did, made the
        cooking figure inherit any heating error, so a building
        overestimating heating also reported overestimated cooking and the
        two could never be separated against measured gas.
        """
        cooking_kwh = self.cfg.get("cooking_kwh")
        if isinstance(cooking_kwh, pd.Series):
            return cooking_kwh.rename("cooking_gas_kWh")

        cooking_active = self.cfg.get("cooking_active")
        if not isinstance(cooking_active, pd.Series):
            return None
        # Scaled by residential_units so a multi-dwelling block gets every
        # dwelling's cooking, matching how Q_ig/elecLoad are already
        # scaled. cooking_kwh above is scaled upstream, in AttributeBuilder.
        units = max(float(self.cfg.get("residential_units") or 1.0), 1.0)
        return dhw_cooking.cooking_gas_energy_kwh(
            cooking_active,
            annual_total_kwh=dhw_cooking.COOKING_ANNUAL_KWH_PER_HOUSEHOLD * units,
        )

    def _readResults(self):
        """
        Populate ``self.detailedResults`` DataFrame and legacy plotting attributes.

        Columns: Heating Load, Cooling Load, T_air, T_sur, T_m, T_e,
        Electricity Load, DHW Load, Cooking Gas Load.  Also sets
        ``Q_sol_win_series`` and ``Q_sol_opaque_series`` for downstream
        plotting, calls :meth:`diagnostics_solar_components`, and calls
        :meth:`_addDhwCooking` for the two DHW/cooking columns.
        """
        self._addDhwCooking()

        self.detailedResults = pd.DataFrame({
            "Heating Load": self.heating_load,
            "Cooling Load": self.cooling_load,
            "T_air": self.T_air,
            "T_sur": self.T_sur,
            "T_m": self.T_m,
            "T_e": self.cfg["weather"]["T"].values,
            "Electricity Load": self.cfg["elecLoad"].values if "elecLoad" in self.cfg else None,
            "DHW Load": self.dhw_kWh.values if self.dhw_kWh is not None else None,
            "Cooking Gas Load": self.cooking_gas_kWh.values if self.cooking_gas_kWh is not None else None,
        }, index=[t for t in self.timeIndex]
        )
        # Legacy/plotting-friendly attributes expected by standard_plots
        self.Q_sol_win_series = np.asarray(self.profiles.get("bQ_sol_Windows", np.zeros(len(self.times))))
        self.Q_sol_opaque_series = np.asarray(self.profiles.get("bQ_sol_Opaque", np.zeros(len(self.times))))
        logger.debug(
            "Solar gains: windows %.2f kWh, opaque %.2f kWh",
            self.Q_sol_win_series.sum(), self.Q_sol_opaque_series.sum(),
        )

        # Ensure temperature arrays exist as 1D numpy arrays (aliases used by plotting)
        self.T_air = np.asarray(self.T_air)
        self.T_m = np.asarray(self.T_m)
        self.T_sur = np.asarray(self.T_sur)

        det = self.diagnostics_solar_components()
        logger.debug("Diagnostic solar components: %s", det)

    def diagnostics_solar_components(self):
        """
        Return a per-component diagnostic summary, also emitted at DEBUG level.

        For each component reports: total area [m²], mean POA [kW/m²],
        conductance H [kW/K], ``H×R_se``, sky thermal radiation correction
        [kW], and annual solar gain profile sum [kWh].

        Returns
        -------
        dict[str, dict]
            Nested dict keyed by component name.
        """
        det = {}
        R_se = float(self.bConst.get("R_se", 0.0))
        h_r = float(self.bConst.get("h_r", 0.0))
        delta_T_sky = float(self.bConst.get("delta_T_sky", 0.0))
        n = len(self.times)

        for comp, elems in self.component_elements.items():
            areas = [float(e.get("area", 0.0)) for e in elems]
            total_area = float(np.sum(areas)) if areas else 0.0

            # area-weighted mean POA (kW/m2)
            poa_vals = []
            for e in elems:
                eid = e.get("id")
                if eid in self._irrad_surf.columns:
                    poa_vals.append(float(self._irrad_surf[eid].mean()))
            mean_poa = float(np.mean(poa_vals)) if poa_vals else 0.0

            # H (aggregated conductance) and derived terms
            H_comp = float(self.bH.get(comp, {}).get("Original", 0.0))
            H_times_Rse = H_comp * R_se
            thermal_rad = H_comp * h_r * R_se * delta_T_sky

            # profile-based solar (kWh/year) if available in profiles
            # Note: Doors are vertical opaque elements; their solar gains are included in bQ_sol_Walls.
            # The Doors row shows mean_poa and area correctly but profile_sum is reported under Walls.
            profile_key = {
                "Windows": "bQ_sol_Windows",
                "Walls": "bQ_sol_Walls",
                "Roof": "bQ_sol_Roof",
                "Floor": "bQ_sol_Floor",
            }.get(comp, None)
            profile_sum = float(np.sum(self.profiles.get(profile_key, np.zeros(n)))) if profile_key else 0.0

            det[comp] = {
                "total_area_m2": total_area,
                "mean_poa_kW_m2": mean_poa,
                "H_kW_per_K": H_comp,
                "H_times_R_se": H_times_Rse,
                "thermal_rad_kW": thermal_rad,
                "profile_sum_kWh": profile_sum,
            }

        if logger.isEnabledFor(logging.DEBUG):
            for comp, info in det.items():
                logger.debug(
                    " - %s: area=%.1f m2, mean_poa=%.4f kW/m2, H=%.4f kW/K, H*R_se=%.4f,"
                    " thermal_rad=%.4f kW, profile_sum=%.2f kWh",
                    comp, info["total_area_m2"], info["mean_poa_kW_m2"], info["H_kW_per_K"],
                    info["H_times_R_se"], info["thermal_rad_kW"], info["profile_sum_kWh"],
                )
            windows_sum = float(np.sum(self.profiles.get("bQ_sol_Windows", np.zeros(n))))
            opaque_sum = float(np.sum(self.profiles.get("bQ_sol_Opaque", np.zeros(n))))
            logger.debug(
                " GLOBAL: windows_total_kWh=%.2f, opaque_total_kWh=%.2f", windows_sum, opaque_sum,
            )
        return det
