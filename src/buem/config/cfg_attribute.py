import logging
import os
from typing import Any

import pandas as pd

from buem.buildings.mapping.live_synthesis import synthesize_missing_openings

# Pure constants, side-effect-free -- re-exported here unchanged so existing
# importers of cfg_attribute.py see no change. Split out specifically so
# geojson_validator.py can import RESIDENTIAL_BUILDING_TYPES etc. for
# request-structure validation without pulling in this module's own eager
# weather fetch below as a side effect -- see building_registry.py's own
# docstring for the full rationale. Guarded by __all__ below: ruff's F401
# "unused import" check is per-file and cannot see other modules importing
# these names *from here*, so without __all__ an automated lint fix would
# delete the re-exports this file does not also use internally.
from buem.config.building_registry import (
    DEFAULT_ARCHETYPE_BY_BUILDING_TYPE,
    DEFAULT_BUILDING_TYPE,
    DEFAULT_COMFORT_CONTROL,
    DEFAULT_COMFORT_T_LB,
    DEFAULT_COMFORT_T_UB,
    DEFAULT_LATITUDE,
    DEFAULT_LONGITUDE,
    DEFAULT_NUM_PERSONS,
    DEFAULT_SETBACK_PROFILE,
    DEFAULT_WEATHER_PROVIDER,
    DEFAULT_YEAR,
    HOUSEHOLD_EQUIPMENT_TYPES,
    LEGACY_EV_EQUIPMENT_ID,
    RESIDENTIAL_BUILDING_TYPES,
    SERVICE_FLOOR_AREA_PER_OCCUPANT_M2,
    derive_service_capacity,
)
from buem.config.weather_cache import get_or_fetch_weather
from buem.env import load_env

from .attribute_types import AttributeCategory, AttributeSpec, AttrType

# Explicit public surface -- includes the building_registry.py re-exports
# above (see that import block's own comment for why this exists: without
# it, a per-file "unused import" lint check can't see that other modules
# import a name *from here*, and can silently delete it).
__all__ = [
    "ATTRIBUTE_SPECS",
    "DEFAULT_ARCHETYPE_BY_BUILDING_TYPE",
    "DEFAULT_BUILDING_TYPE",
    "DEFAULT_COMFORT_T_LB",
    "DEFAULT_COMFORT_T_UB",
    "DEFAULT_LATITUDE",
    "DEFAULT_LONGITUDE",
    "DEFAULT_NUM_PERSONS",
    "DEFAULT_WEATHER_PROVIDER",
    "DEFAULT_YEAR",
    "HOUSEHOLD_EQUIPMENT_TYPES",
    "LEGACY_EV_EQUIPMENT_ID",
    "RESIDENTIAL_BUILDING_TYPES",
    "SERVICE_FLOOR_AREA_PER_OCCUPANT_M2",
    "cfg",
    "derive_service_capacity",
]

logger = logging.getLogger(__name__)

load_env()  # ensure BUEM_WEATHER_DATA_DIR/WEATHER_DATA_DIR are set before the fetch below

# occupancy (https://github.com/UU-BUEM/occupancy) is a compulsory
# dependency, same treatment as weather (https://github.com/UU-BUEM/weather)
# -- every Q_ig/elecLoad/occ_nothome/occ_sleeping value comes from its real
# HouseholdProfile/ServiceBuildingProfile generation, so it's imported
# unconditionally like pandas/pvlib.
from occupancy import ElectricityConsumptionProfile, HouseholdProfile, to_buem_profiles  # type: ignore[import]

# Real weather-module fetch for the module-level default location above (used
# by ATTRIBUTE_SPECS["weather"].default below, and by anything that imports
# this module without going through AttributeBuilder's per-building fetch --
# e.g. `buem run`'s demo path, cfg_building.WeatherConfig(None)). Cached to a
# local feather file keyed by (provider, lat, lon, year) via
# weather_cache.get_or_fetch_weather, exactly like any other building's fetch
# -- there is no bundled/shipped weather data file anymore, only this
# locally-generated cache of a real fetch. Requires BUEM_WEATHER_DATA_DIR (or
# weather's own WEATHER_DATA_DIR) to point at processed provider archives.
df_weather = get_or_fetch_weather(
    DEFAULT_LATITUDE, DEFAULT_LONGITUDE, DEFAULT_YEAR, DEFAULT_WEATHER_PROVIDER
)

main_index = df_weather.index
n_hours = len(main_index)
temp_profile = df_weather["T"]
ghi_profile = df_weather["GHI"]
dni_profile = df_weather["DNI"]
dhi_profile = df_weather["DHI"]

# Generate Q_ig/elecLoad/occ_nothome/occ_sleeping via occupancy's real
# HouseholdProfile + ElectricityConsumptionProfile + to_buem_profiles()
# pipeline -- no fallback (occupancy is compulsory, see module-top import).
# seed left at its dataclass default (None), not a buem-owned constant --
# occupancy v5.0.0's derive_default_seed() makes None itself deterministic
# (same num_persons/year/archetype/region -> same seed every time), so buem
# no longer needs to manufacture and pass its own seed value at all (see
# building_registry.py's comment for the full reasoning).
_household = HouseholdProfile(num_persons=DEFAULT_NUM_PERSONS, year=DEFAULT_YEAR)
_elec = ElectricityConsumptionProfile(occupancy_profile=_household)
_buem_inputs = to_buem_profiles(_elec.to_result())


def _same_hour(series: pd.Series) -> pd.Series:
    """Align an occupancy series (hour-start labels, 00:00) to the weather
    index (often hour-midpoint labels, 00:30) by the hour both fall in. A
    nearest-label match breaks the 30-minute tie towards the next hour and
    shifts the profile one hour early."""
    source = series.copy()
    source.index = series.index.floor("h")
    aligned = source.reindex(main_index.floor("h"), fill_value=0.0)
    aligned.index = main_index
    return aligned


realistic_elec_load = _same_hour(_buem_inputs["elecLoad"])
realistic_elec_load.name = "elecLoad"
q_ig_profile = _same_hour(_buem_inputs["Q_ig"])
occ_nothome_profile = _same_hour(_buem_inputs["occ_nothome"])
occ_sleeping_profile = _same_hour(_buem_inputs["occ_sleeping"])

# Build attribute specs using realistic electricity load
ATTRIBUTE_SPECS: dict[str, AttributeSpec] = {
    "weather": AttributeSpec(
        name="weather",
        category=AttributeCategory.WEATHER,
        type=AttrType.DATAFRAME,
        default=pd.DataFrame({
            "T": temp_profile,
            "GHI": ghi_profile,
            "DNI": dni_profile,
            "DHI": dhi_profile,
        }, index=main_index),
        doc="Weather DataFrame with columns T, GHI, DNI, DHI indexed by datetimes."
    ),
    "bldg_tabula_id": AttributeSpec(
        "bldg_tabula_id",
        AttributeCategory.FIXED,
        AttrType.STR,
        "NL.N.MFH.01.Gen",
        doc=(
            "TABULA archetype code (Code_BuildingVariant, e.g. "
            "'DE.N.MFH.03.Gen.ReEx.001.001'). Explicit override for the live "
            "LOD2->LOD3 envelope synthesis (buem.buildings.mapping."
            "live_synthesis) -- tried before the building_type/"
            "construction_period/country match. This module's own default "
            "('NL.N.MFH.01.Gen') does not match any row in the bundled "
            "(Germany-only) reference sheet, so it exercises the "
            "building_type/construction_period/country fallback instead --"
            " that's expected, not a bug."
        ),
    ),
    "costdatapath": AttributeSpec(
        "costdatapath",
        AttributeCategory.FIXED,
        AttrType.STR,
        os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "data", "default_2016.xlsx")
        ),
    ),
    "refurbishment": AttributeSpec("refurbishment", AttributeCategory.BOOLEAN, AttrType.BOOL, False, doc="Deprecated: refurbishment decisions not used in parameterized model"),
    "force_refurbishment": AttributeSpec("force_refurbishment", AttributeCategory.BOOLEAN, AttrType.BOOL, False, doc="Deprecated"),
    "occControl": AttributeSpec("occControl", AttributeCategory.BOOLEAN, AttrType.BOOL, False, doc="Deprecated"),
    "nightReduction": AttributeSpec("nightReduction", AttributeCategory.BOOLEAN, AttrType.BOOL, False, doc="Deprecated"),
    "capControl": AttributeSpec("capControl", AttributeCategory.BOOLEAN, AttrType.BOOL, False, doc="Deprecated"),
    "elecLoad": AttributeSpec("elecLoad", AttributeCategory.FIXED, AttrType.SERIES,
                              default=realistic_elec_load,  # Use occupancy-based calculation
                              doc="Electric internal load profile from occupancy simulation (pd.Series)"),
    "Q_ig": AttributeSpec(
        "Q_ig",
        AttributeCategory.FIXED,
        AttrType.SERIES,
        default=q_ig_profile,
        doc="Internal gains profile (pd.Series), kW. From occupancy.to_buem_profiles().",
    ),
    "occ_nothome": AttributeSpec("occ_nothome", AttributeCategory.FIXED, AttrType.SERIES,
                                 default=occ_nothome_profile,
                                 doc="Occupancy away profile (fraction not home). From occupancy.to_buem_profiles()."),
    "occ_sleeping": AttributeSpec("occ_sleeping", AttributeCategory.FIXED, AttrType.SERIES,
                                  default=occ_sleeping_profile,
                                  doc="Sleeping occupancy profile (fraction asleep). From occupancy.to_buem_profiles()."),
    "dhw_liters": AttributeSpec(
        "dhw_liters", AttributeCategory.FIXED, AttrType.SERIES,
        default=None,
        doc="Hourly domestic-hot-water draw volume (liters, pd.Series). "
            "From occupancy.generate_dhw_draws()['dhw_liters_total'] -- "
            "residential only (occupancy's DHW model isn't wired to service "
            "buildings yet). Optional: None means ModelBUEM._addDhwCooking() "
            "won't compute dhw_kWh, not an error -- unlike elecLoad/Q_ig/"
            "occ_nothome/occ_sleeping above, this is not a required key. "
            "default=None (not an eagerly-generated series like the four "
            "above) so the module-level demo cfg isn't forced to pay DHW "
            "generation's cost/randomness at import time; a real request "
            "via AttributeBuilder always supplies a real one. See "
            "buem.thermal.dhw_cooking.",
    ),
    "cooking_active": AttributeSpec(
        "cooking_active", AttributeCategory.FIXED, AttrType.SERIES,
        default=None,
        doc="Hourly boolean/0-1 series (pd.Series) flagging when a "
            "household's electric-kitchen equipment was active. From "
            "occupancy.to_buem_profiles()'s optional 5th key. Optional, "
            "same None-means-not-computed convention as dhw_liters above. "
            "Used only as a fallback timing signal now that cooking_kwh "
            "below carries occupancy's own per-appliance energy.",
    ),
    "dhw_kwh": AttributeSpec(
        "dhw_kwh", AttributeCategory.FIXED, AttrType.SERIES,
        default=None,
        doc="Hourly domestic-hot-water energy (kWh, pd.Series), priced "
            "per fixture. occupancy resolves basin, kitchen-sink, shower "
            "and bath draws separately and each is delivered at its own "
            "temperature, so this is more accurate than applying one "
            "blended delta-T to dhw_liters above -- which is what "
            "ModelBUEM falls back to when this is absent. Optional, same "
            "None-means-not-computed convention as dhw_liters.",
    ),
    "cooking_kwh": AttributeSpec(
        "cooking_kwh", AttributeCategory.FIXED, AttrType.SERIES,
        default=None,
        doc="Hourly cooking energy (kWh, pd.Series), generated by "
            "occupancy's own stochastic appliance model restricted to its "
            "'kitchen' equipment category (hob, oven, microwave, kettle and "
            "small cooking appliances). Both when a household cooks and how "
            "much each event draws therefore come from occupancy's "
            "per-appliance draws and that household's own ownership of each "
            "appliance -- not from a fixed annual figure, and not from the "
            "building's heating demand. Optional, same "
            "None-means-not-computed convention as dhw_liters above.",
    ),
    "cooking_carrier": AttributeSpec(
        "cooking_carrier", AttributeCategory.FIXED, AttrType.STR, "electric",
        doc="Energy carrier the household cooks with: 'electric' (default), "
            "'gas' or 'none'. occupancy models cooking appliances "
            "electrically, so their energy already sits inside elecLoad. "
            "'electric' leaves it there and reports no separate cooking "
            "term, which is correct for the induction/electric hobs that "
            "now dominate the Dutch stock and cannot double-count. 'gas' "
            "moves that same energy out of elecLoad and reports it as "
            "cooking_gas_kWh instead, for a household whose hob really is "
            "gas. 'none' drops the cooking term without moving anything. "
            "See AttributeBuilder.generate_electricity_profile() and "
            "ModelBUEM._addDhwCooking().",
    ),
    "setback_profile": AttributeSpec(
        "setback_profile", AttributeCategory.FIXED, AttrType.STR, DEFAULT_SETBACK_PROFILE,
        doc="Name of a heating-setpoint setback profile from "
            "data/reference/setback_profiles.csv ('night_only', "
            "'night_and_away', 'deep'), turning comfortT_lb into an hourly "
            "schedule driven by occ_nothome/occ_sleeping -- ISO 13790 "
            "section 13.2.1 intermittent heating for the hourly method. "
            "Default 'night_and_away'; 'none' (or None) keeps a constant "
            "setpoint. An explicitly supplied hourly comfortT_lb takes "
            "precedence. See buem.config.setback.",
    ),
    "heating_limit_T": AttributeSpec(
        "heating_limit_T", AttributeCategory.FIXED, AttrType.FLOAT, None,
        doc="Heating-limit temperature [degC]: on calendar days whose mean "
            "outdoor temperature exceeds it, no heating is delivered (the "
            "lower comfort bound drops to a 5 degC frost-protection floor; cooling is unaffected), as with "
            "a heating system switched off outside the heating season. None "
            "(the default) disables the rule. Composes with setback_profile. "
            "See buem.config.setback.apply_heating_limit.",
    ),
    "include_dhw": AttributeSpec(
        "include_dhw", AttributeCategory.FIXED, AttrType.BOOL, True,
        doc="Whether to report domestic-hot-water energy alongside the "
            "space-heating result. False suppresses dhw_kWh without "
            "affecting the 5R1C solve, which never consumes it. Useful "
            "where DHW is met by a separate system whose demand the caller "
            "accounts for itself.",
    ),
    "latitude": AttributeSpec("latitude", AttributeCategory.FIXED, AttrType.FLOAT, DEFAULT_LATITUDE),
    "longitude": AttributeSpec("longitude", AttributeCategory.FIXED, AttrType.FLOAT, DEFAULT_LONGITUDE),
    # New structured component tree: component-level U (same for all elements) + element list
    "components": AttributeSpec(
        "components",
        AttributeCategory.OTHER,
        AttrType.OBJECT,
        default={
            # Geometry represents a realistic ~100 m2 Dutch residential building
            # footprint (TABULA-style wall/roof/floor proportions).
            #
            # Windows/Doors/Ventilation are deliberately *absent* here -- they
            # are synthesized internally by CfgBuilding.to_cfg_dict() from this
            # Walls geometry (buem.buildings.mapping.live_synthesis), the same
            # way a real EnerPlanET request that omits LOD3 detail is handled
            # (see CLAUDE.md "LOD3 envelope synthesis is internal to buem").
            # This demo previously hand-picked Windows/Doors/Ventilation values
            # that did not follow buildings.rst's documented sizing rules;
            # letting the real synthesis path fill them in keeps this default
            # an honest example of what buem actually computes, not a
            # hand-tuned stand-in.
            #
            # Wall areas below are GROSS (full wall footprint, not yet net of
            # window/door area) -- synthesis shrinks them to net opaque area
            # itself; do not also hand-subtract window/door area here.
            # Wall_1 (south, az=180) carries most solar gain; Wall_2 (north+east+west
            # combined, modelled north-facing az=0) has near-zero solar contribution
            # but accounts for the full N/E/W envelope conductance.
            # pvlib tilt convention: 0=horizontal-up, 90=vertical, 180=horizontal-down.
            "Walls": {
                "U": 1.61,
                "b_transmission": 1.0,
                "elements": [
                    {"id": "Wall_1", "area": 53.0, "azimuth": 180.0, "tilt": 90.0},  # South facade (gross)
                    {"id": "Wall_2", "area": 80.0, "azimuth":   0.0, "tilt": 90.0},  # N+E+W combined (gross), north-facing = minimal solar
                ],
            },
            "Roof": {
                "U": 1.54,
                "elements": [
                    {"id": "Roof_1", "area": 60.0, "azimuth": 180.0, "tilt": 30.0},  # Pitched roof: 50 m2 footprint / cos(30)
                ],
            },
            "Floor": {"U": 1.72, "elements": [{"id": "Floor_1", "area": 50.0, "azimuth": 0.0, "tilt": 180.0}]},  # Ground floor footprint; tilt 180=downward, no solar
        },
        doc=(
            "Structured component tree. Component-level 'U' applies to all "
            "elements; elements list carries per-surface geometry and area. "
            "Windows/Doors/Ventilation are synthesized internally from Walls "
            "by CfgBuilding.to_cfg_dict() when the caller omits them -- see "
            "buem.buildings.mapping.live_synthesis; supply them explicitly "
            "here (non-empty 'elements') to opt out of synthesis for a "
            "given component."
        ),
    ),
    "A_ref": AttributeSpec("A_ref", AttributeCategory.FIXED, AttrType.FLOAT, 100.0),  # Realistic reference floor area
    "h_room": AttributeSpec("h_room", AttributeCategory.FIXED, AttrType.FLOAT, 2.5),
    "n_air_infiltration": AttributeSpec("n_air_infiltration", AttributeCategory.FIXED, AttrType.FLOAT, 0.5),
    "n_air_use": AttributeSpec("n_air_use", AttributeCategory.FIXED, AttrType.FLOAT, 0.5),
    "design_T_min": AttributeSpec("design_T_min", AttributeCategory.FIXED, AttrType.FLOAT, -12.0),
    "onlyEnergyInvest": AttributeSpec("onlyEnergyInvest", AttributeCategory.BOOLEAN, AttrType.BOOL, False),
    "g_gl_n_Window": AttributeSpec("g_gl_n_Window", AttributeCategory.FIXED, AttrType.FLOAT, 0.5),
    "thermalClass": AttributeSpec("thermalClass", AttributeCategory.FIXED, AttrType.STR, "medium"),
    "c_m": AttributeSpec(
        "c_m",
        AttributeCategory.FIXED,
        AttrType.FLOAT,
        175.0,
        doc="Specific thermal capacity of building mass [kJ/m²K]. ISO 13790 medium class midpoint: (137.5+212.5)/2=175.",
    ),
    "comfortT_lb": AttributeSpec(
        "comfortT_lb", AttributeCategory.FIXED, AttrType.FLOAT, DEFAULT_COMFORT_T_LB,
        doc=(
            "Heating setpoint / lower comfort bound [degC]. Scalar, or a "
            "pd.Series aligned to the weather index for a real setback "
            "schedule. See building_registry.DEFAULT_COMFORT_T_LB."
        ),
    ),
    "comfortT_ub": AttributeSpec(
        "comfortT_ub", AttributeCategory.FIXED, AttrType.FLOAT, DEFAULT_COMFORT_T_UB,
        doc=(
            "Cooling setpoint / upper comfort bound [degC]. Scalar, or a "
            "pd.Series aligned to the weather index. See "
            "building_registry.DEFAULT_COMFORT_T_UB."
        ),
    ),
    "F_sh_vert": AttributeSpec("F_sh_vert", AttributeCategory.FIXED, AttrType.FLOAT, 0.75),  # Realistic shading for Netherlands
    "F_sh_hor": AttributeSpec("F_sh_hor", AttributeCategory.FIXED, AttrType.FLOAT, 0.80),  # Realistic shading for Netherlands
    "F_f": AttributeSpec("F_f", AttributeCategory.FIXED, AttrType.FLOAT, 0.2),
    "F_w": AttributeSpec("F_w", AttributeCategory.FIXED, AttrType.FLOAT, 1.0),
    "F_red_htr": AttributeSpec(
        "F_red_htr",
        AttributeCategory.FIXED,
        AttrType.FLOAT,
        1.0,
        doc=(
            "Intermittent heating reduction factor (ISO 13790 §13.2.2), a seasonal-method "
            "correction. 1.0 = none; leave at 1.0 when the hourly comfort bounds already "
            "describe intermittent heating."
        ),
    ),
    "solve_method": AttributeSpec(
        "solve_method", AttributeCategory.FIXED, AttrType.STR, "iso",
        doc=(
            "'iso' (default): the direct hour-by-hour procedure of ISO 13790 Annex C.4, "
            "no optimisation; 'lp': the year as one linear programme, kept for "
            "verification. Both return the same loads."
        ),
    ),
    "mass_scheme": AttributeSpec(
        "mass_scheme", AttributeCategory.FIXED, AttrType.STR, "cn",
        doc="Mass-node integration: 'cn' (Crank-Nicolson, ISO 13790 Eq. C.4) or 'euler'.",
    ),
    "comfort_control": AttributeSpec(
        "comfort_control", AttributeCategory.FIXED, AttrType.STR, DEFAULT_COMFORT_CONTROL,
        doc=(
            "Temperature held within comfortT_lb/ub: 'air', or 'operative' "
            "(0.3 air + 0.7 surface, ISO 13790 Eq. C.11; the quantity EN 16798-1 set-points refer to)."
        ),
    ),
    "h_tr_em_method": AttributeSpec(
        "h_tr_em_method", AttributeCategory.FIXED, AttrType.STR, "iso",
        doc=(
            "Mass-to-exterior conductance: 'iso' = 1/(1/H_tr,op - 1/H_tr,ms) (ISO 13790 "
            "§12.2.2), 'direct' = H_tr,op."
        ),
    ),
    "eta_ve_rec": AttributeSpec(
        "eta_ve_rec", AttributeCategory.FIXED, AttrType.FLOAT, 0.0,
        doc=(
            "Heat-recovery efficiency of the ventilation system, in [0, 1). Reduces the "
            "use-related air change only: H_ve = rho*c*V*(n_air_infiltration + "
            "n_air_use*(1 - eta_ve_rec)). 0 = no heat recovery."
        ),
    ),
    "delta_U_tb": AttributeSpec(
        "delta_U_tb", AttributeCategory.FIXED, AttrType.FLOAT, 0.0,
        doc=(
            "Thermal-bridge surcharge on the U-value of every envelope element [W/(m2K)] "
            "(TABULA delta_U_ThermalBridging): H_tb = delta_U_tb * sum(b_tr * A), part of the "
            "opaque conductance. 0 = thermal bridges not modelled."
        ),
    ),
    "max_heating_power": AttributeSpec(
        "max_heating_power", AttributeCategory.FIXED, AttrType.STR, None,
        doc=(
            "Available heating power (ISO 13790 C.4.3): a number [kW], 'design' for the "
            "design heat load, or None (default) for unlimited power, i.e. the energy need. "
            "Applied by the direct solve (solve_method='iso')."
        ),
    ),
    "max_cooling_power": AttributeSpec(
        "max_cooling_power", AttributeCategory.FIXED, AttrType.FLOAT, None,
        doc=(
            "Available cooling power [kW] (ISO 13790 C.4.3); None (default) = unlimited. "
            "Applied by the direct solve (solve_method='iso')."
        ),
    ),
    "sky_radiation": AttributeSpec(
        "sky_radiation", AttributeCategory.FIXED, AttrType.STR, "iso",
        doc=(
            "Thermal radiation to the sky: 'iso' applies ISO 13790 §11.3.5 to every exterior "
            "window, wall, door and roof (form factor 0.5 vertical, 1 horizontal); "
            "'windows_only' applies it to windows alone without a form factor."
        ),
    ),
    "n_air_window_max": AttributeSpec(
        "n_air_window_max",
        AttributeCategory.FIXED,
        AttrType.FLOAT,
        0.0,
        doc=(
            "Summer window ventilation (night flushing): the largest extra "
            "air change rate [1/h] occupants can add by opening windows, on "
            "top of n_air_infiltration + n_air_use. The LP opens them only "
            "where it saves cooling, and only in hours where outdoor air "
            "is at or below comfortT_lb or at least 1 K below the "
            "window-free indoor temperature (a first pass), so ventilation "
            "always cools. 0 = off (default, results unchanged). LP path "
            "only; doubles the solve time when on."
        ),
    ),
    "ventControl": AttributeSpec("ventControl", AttributeCategory.BOOLEAN, AttrType.BOOL, False),
    "control": AttributeSpec("control", AttributeCategory.BOOLEAN, AttrType.BOOL, False),
    "building_type": AttributeSpec(
        "building_type",
        AttributeCategory.FIXED,
        AttrType.STR,
        DEFAULT_BUILDING_TYPE,
        doc=(
            "TABULA residential size class (SFH/MFH/TH/AB, see "
            "RESIDENTIAL_BUILDING_TYPES) or one of occupancy's service-building "
            "type ids (supermarket/office/restaurant/school/hotel/bakery/"
            "warehouse/clinic). Selects HouseholdProfile vs. ServiceBuildingProfile "
            "in AttributeBuilder.generate_electricity_profile(); also one of the "
            "TABULA archetype match keys for live LOD2->LOD3 envelope synthesis "
            "(buem.buildings.mapping.live_synthesis, via CfgBuilding.to_cfg_dict())."
        ),
    ),
    "construction_period": AttributeSpec(
        "construction_period",
        AttributeCategory.FIXED,
        AttrType.STR,
        "",
        doc=(
            "TABULA construction-year class (e.g. 'DE.04', or the bare '04' "
            "form EnerPlanET's v3/v4 send -- see CLAUDE.md 'v2 vs v3/v4 "
            "request formats'). Already forwarded end-to-end from a real v3 "
            "request's building.construction_period by "
            "geojson_validator.py::_convert_v3_to_v2(); registered here so "
            "CfgBuilding retains it (attributes not in ATTRIBUTE_SPECS are "
            "dropped by CfgBuilding._build_internal_cfg). Used, together "
            "with building_type/country, to resolve a TABULA archetype for "
            "live envelope synthesis -- see bldg_tabula_id and "
            "tabula_helpers.lookup_tabula_archetype. Empty string (no "
            "match) falls back to documented safe-default ratios."
        ),
    ),
    "country": AttributeSpec(
        "country",
        AttributeCategory.FIXED,
        AttrType.STR,
        "NL",
        doc=(
            "ISO 3166-1 alpha-2 country code. Same forwarding/registration "
            "rationale as construction_period above. The bundled TABULA "
            "reference sheet (tabula_building_child_features.xlsx) "
            "currently only covers 'DE', so this module's own 'NL' default "
            "deliberately exercises live_synthesis's safe-default-ratio "
            "fallback rather than a real TABULA match -- expected, not a bug."
        ),
    ),
    "capacity": AttributeSpec(
        "capacity",
        AttributeCategory.FIXED,
        AttrType.INT,
        None,
        doc=(
            "Service-building capacity (e.g. seats, beds, staff) passed to "
            "occupancy.ServiceBuildingProfile. Ignored for residential "
            "building_type values, where num_persons applies instead. "
            "None uses the service type's own capacity_default."
        ),
    ),
    "num_persons": AttributeSpec(
        "num_persons", AttributeCategory.FIXED, AttrType.INT, None,
        doc=(
            "Occupants per dwelling, for occupancy profile generation. "
            "For a multi-dwelling building (see residential_units) this is "
            "the size of one household, not the building's total occupancy. "
            "None (the default) resolves a real per-building-type figure "
            "from data/reference/num_persons_by_building_type.csv, keyed on "
            "building_type plus country/region_code where those are known, "
            "falling back to building_registry.DEFAULT_NUM_PERSONS. An "
            "explicit caller value always wins. Ignored for "
            "service-building types, where capacity applies instead."
        ),
    ),
    "region_code": AttributeSpec(
        "region_code", AttributeCategory.FIXED, AttrType.STR, None,
        doc=(
            "Statistical region identifier, interpreted by the country's "
            "own scheme rather than by buem -- a CBS 'RegioS' municipality "
            "code such as 'GM0200' for the Netherlands. Used only to select "
            "a region-specific row from "
            "data/reference/num_persons_by_building_type.csv; an unknown "
            "code falls back to the country-wide row, so supplying a wrong "
            "one degrades rather than fails."
        ),
    ),
    "window_to_wall_ratio": AttributeSpec(
        "window_to_wall_ratio", AttributeCategory.FIXED, AttrType.FLOAT, None,
        doc=(
            "Fraction of each exposed wall's area that is glazed, in "
            "[0, 1). Applied uniformly to every wall; each synthesized "
            "window inherits its host wall's own azimuth and tilt, so "
            "orientation follows the real geometry. Used only when the "
            "request supplies no explicit Windows component. None "
            "(default) uses building_registry.DEFAULT_WINDOW_TO_WALL_RATIO. "
            "An out-of-range value raises rather than silently reverting "
            "to the default."
        ),
    ),
    "residential_units": AttributeSpec(
        "residential_units", AttributeCategory.FIXED, AttrType.FLOAT, 1.0,
        doc=(
            "Number of dwellings in this building. 1.0 for single-dwelling "
            "houses (SFH/TH); the real dwelling count for apartment blocks "
            "and multi-family buildings (AB/MFH), where one building_id "
            "represents the whole block. Values > 1.0 (with no "
            "use_provided_elecLoad override) generate that many distinct, "
            "independently-seeded households and sum them, scaled by "
            "dwellings / n (n capped at 20) -- rather than generating one "
            "household and multiplying its Q_ig/elecLoad by the dwelling "
            "count, which made every dwelling peak at the same hour and "
            "overstated the building's coincident peak (occupancy/#14). "
            "The aggregate still matches the whole-block envelope the "
            "5R1C solve uses. See "
            "AttributeBuilder._generate_multi_dwelling_household()/"
            "generate_electricity_profile()."
        ),
    ),
    "archetype": AttributeSpec(
        "archetype",
        AttributeCategory.FIXED,
        AttrType.STR,
        None,
        doc=(
            "occupancy household archetype (generic/working_couple/"
            "family_with_children/retired_single/student_shared) passed to "
            "occupancy.HouseholdProfile. Residential only -- ignored for "
            "service-building types. None falls back to "
            "DEFAULT_ARCHETYPE_BY_BUILDING_TYPE.get(building_type, 'generic')."
        ),
    ),
    "equipment": AttributeSpec(
        "equipment",
        AttributeCategory.OTHER,
        AttrType.OBJECT,
        None,
        doc=(
            "Optional per-item household-equipment inclusion/exclusion map: "
            "{equipment_id: bool, ...}, where each equipment_id is one of "
            "HOUSEHOLD_EQUIPMENT_TYPES (occupancy's registered household "
            "appliances). The former 'ev_charger' id is still accepted and "
            "is translated to has_ev (an electric vehicle is no longer an "
            "appliance item). true guarantees the item is treated as owned "
            "(overrides its normal ownership-probability draw); false "
            "guarantees it's excluded entirely; an omitted id uses "
            "occupancy's own archetype-adjusted default for that item. "
            "Residential building_type only -- ignored (with a logged "
            "warning) for service-building types, since "
            "occupancy.ServiceBuildingProfile has no per-item equipment "
            "selection. None (default) uses occupancy's own default "
            "equipment set."
        ),
    ),
    "year": AttributeSpec("year", AttributeCategory.FIXED, AttrType.INT, DEFAULT_YEAR, doc="Default year for profile generation"),
    "seed": AttributeSpec(
        "seed",
        AttributeCategory.FIXED,
        AttrType.INT,
        None,
        doc=(
            "RNG seed for occupancy profile generation. Internal-only -- "
            "not part of the EnerPlanET request contract (deliberately "
            "absent from the v3/v4 request schemas and not forwarded by "
            "_convert_v3_to_v2()). Default is None: buem does not "
            "manufacture or own a default seed value. When None and "
            "AttributeBuilder was constructed with a real building_id, "
            "AttributeBuilder.generate_electricity_profile() resolves it to "
            "occupancy.building_seed(building_id, year=weather_year) -- a "
            "stable seed derived from that external identifier, so two "
            "buildings sharing every other construction input (type/"
            "archetype, num_persons/capacity, year, region) no longer "
            "collide onto the same profile (occupancy/#15). Without a "
            "building_id, None flows straight through to occupancy's "
            "HouseholdProfile/ElectricityConsumptionProfile/"
            "ServiceBuildingProfile/generate_dhw_draws(), each of which "
            "derives its own deterministic seed from the profile's own "
            "construction inputs (occupancy.core.seed.derive_default_seed) "
            "-- the same building always resolves to the same seed and "
            "therefore the same profile either way, with no buem-side "
            "bookkeeping required. Still overridable for direct "
            "AttributeBuilder calls or tests wanting one specific, "
            "caller-chosen value."
        ),
    ),
    "use_provided_elecLoad": AttributeSpec(
        "use_provided_elecLoad",
        AttributeCategory.BOOLEAN,
        AttrType.BOOL,
        False,
        doc=(
            "If true, substitute the provided elecLoad series for the "
            "occupancy-generated one via occupancy.to_buem_profiles(elec_load=...) "
            "-- Q_ig/occ_nothome/occ_sleeping still come from a real "
            "HouseholdProfile/ServiceBuildingProfile generation, only "
            "elecLoad itself is overridden. Does not skip the occupancy "
            "call entirely -- that would also lose "
            "Q_ig/occ_nothome/occ_sleeping."
        ),
    ),
    "has_ev": AttributeSpec(
        "has_ev",
        AttributeCategory.BOOLEAN,
        AttrType.BOOL,
        True,
        doc=(
            "Whether the household owns an electric vehicle (residential "
            "building_type only). true (default): one EV per dwelling; "
            "false: none; null: unknown -- each dwelling draws ownership "
            "from ev_ownership_probability (occupancy's default 0.20). A "
            "multi-dwelling building without an explicit has_ev draws per "
            "dwelling. EV home charging is reported as ev_charging_kW and "
            "is never part of elecLoad: it is not an internal heat gain."
        ),
    ),
    "ev_ownership_probability": AttributeSpec(
        "ev_ownership_probability",
        AttributeCategory.FIXED,
        AttrType.FLOAT,
        None,
        doc=(
            "EV ownership probability in [0, 1] for households whose EV "
            "ownership is unknown. Supplying it without an explicit has_ev "
            "makes ownership unknown (drawn). None uses occupancy's own "
            "default."
        ),
    ),
    "ev_charger_kw": AttributeSpec(
        "ev_charger_kw",
        AttributeCategory.FIXED,
        AttrType.FLOAT,
        None,
        doc=(
            "Home EV charger power in kW (None: occupancy's default, 7.4 "
            "kW). Charging sessions shorten or lengthen accordingly; the "
            "car's own on-board limit still applies."
        ),
    ),
    "ev_config": AttributeSpec(
        "ev_config",
        AttributeCategory.OTHER,
        AttrType.OBJECT,
        None,
        doc=(
            "Optional overrides of occupancy's EV parameters (a mapping "
            "deep-merged over occupancy's households/data/ev.json, e.g. "
            "survey-derived departure/arrival distributions or battery "
            "size). Unknown keys raise."
        ),
    ),
    "ev_charging_kW": AttributeSpec(
        "ev_charging_kW",
        AttributeCategory.FIXED,
        AttrType.SERIES,
        None,
        doc=(
            "Measured home EV charging (kW, hourly), e.g. from a survey "
            "charging log or a sub-meter. When given it replaces occupancy's "
            "EV simulation for the whole building, and is what "
            "elecLoad_includes_ev subtracts from a metered total."
        ),
    ),
    "elecLoad_includes_ev": AttributeSpec(
        "elecLoad_includes_ev",
        AttributeCategory.BOOLEAN,
        AttrType.BOOL,
        False,
        doc=(
            "Only with use_provided_elecLoad: the supplied elecLoad is a "
            "meter total that includes home EV charging. The measured "
            "ev_charging_kW series is then subtracted before elecLoad is "
            "used as an internal gain. Requires ev_charging_kW when the "
            "household has an EV: a simulated EV series matches a meter "
            "only on average, not hour by hour."
        ),
    ),
    "has_pv": AttributeSpec(
        "has_pv",
        AttributeCategory.BOOLEAN,
        AttrType.BOOL,
        False,
        doc=(
            "Whether the building already has a rooftop photovoltaic (PV) "
            "system. Any building_type. A building fact only: buem is a "
            "demand model and does not compute PV output (that is "
            "conversion-technologies' generation_technologies, consistent "
            "with EnerPlanET's pysam-pv); the flag does not change the "
            "thermal results. Sending pv_capacity_kwp or pv_kW without "
            "has_pv implies has_pv=true."
        ),
    ),
    "pv_capacity_kwp": AttributeSpec(
        "pv_capacity_kwp",
        AttributeCategory.FIXED,
        AttrType.FLOAT,
        None,
        doc=(
            "Installed PV peak power in kWp (> 0). None with has_pv=true: "
            "the size is unknown and left to the downstream model."
        ),
    ),
    "pv_kW": AttributeSpec(
        "pv_kW",
        AttributeCategory.FIXED,
        AttrType.SERIES,
        None,
        doc=(
            "The building's PV output (kW AC, hourly): inverter data, or a "
            "modelled series from conversion-technologies' PV generation. "
            "Used only by elecLoad_net_of_pv."
        ),
    ),
    "elecLoad_net_of_pv": AttributeSpec(
        "elecLoad_net_of_pv",
        AttributeCategory.BOOLEAN,
        AttrType.BOOL,
        False,
        doc=(
            "Only with use_provided_elecLoad: the supplied elecLoad is a net "
            "meter reading (import minus export, may be negative) of a "
            "building with PV. buem adds the supplied pv_kW back to get "
            "gross use before it becomes an internal gain. Refused with "
            "has_battery: the battery's charging and discharging are hidden "
            "in the net reading. A modelled pv_kW follows the weather data, "
            "not the real panels, so hourly gross use is then an estimate; "
            "inverter data is exact."
        ),
    ),
    "has_battery": AttributeSpec(
        "has_battery",
        AttributeCategory.BOOLEAN,
        AttrType.BOOL,
        False,
        doc=(
            "Whether the building already has a stationary home battery "
            "(not the electric vehicle's battery: see has_ev). Any "
            "building_type. buem does not model battery operation; the flag "
            "and battery_capacity_kwh are carried to the outputs for an "
            "energy-system model, which decides charging and discharging. "
            "Sending battery_capacity_kwh without has_battery implies "
            "has_battery=true."
        ),
    ),
    "battery_capacity_kwh": AttributeSpec(
        "battery_capacity_kwh",
        AttributeCategory.FIXED,
        AttrType.FLOAT,
        None,
        doc=(
            "Usable energy capacity of the stationary battery in kWh (> 0). "
            "None with has_battery=true: the size is unknown and left to "
            "the downstream model."
        ),
    ),
    "weather_provider": AttributeSpec(
        "weather_provider", AttributeCategory.FIXED, AttrType.STR, DEFAULT_WEATHER_PROVIDER,
        doc="Weather source for the per-location fetch: 'merra-2' (default), 'era5-land', or 'cosmo-rea6'."
    ),
    "use_provided_weather": AttributeSpec(
        "use_provided_weather", AttributeCategory.BOOLEAN, AttrType.BOOL, False,
        doc="If true, keep the provided weather DataFrame instead of dynamically fetching one for (latitude, longitude, year)."
    ),
}

# Legacy default cfg dict (keeps existing API for other modules)
cfg: dict[str, Any] = {spec.name: spec.default for spec in ATTRIBUTE_SPECS.values()}
# Ensure the DataFrame is the actual DataFrame object (already set in spec defaults)
cfg["weather"] = ATTRIBUTE_SPECS["weather"].default

# ATTRIBUTE_SPECS["components"].default above deliberately carries only
# Walls/Roof/Floor (see its own comment) -- CfgBuilding.to_cfg_dict() is the
# usual place Windows/Doors/Ventilation get synthesized (buem.buildings.
# mapping.live_synthesis), but some callers (e.g. ModelBUEM in tests/
# buem.main's demo path) use this legacy `cfg` dict directly, bypassing
# CfgBuilding entirely -- model_buem.py treats "Ventilation" as a required
# component and would raise if it were simply absent. Apply the same
# synthesis here once at import time so `cfg`/DEFAULT_CFG stays a complete,
# directly-runnable config exactly like before this change, and idempotent
# to call again from CfgBuilding.to_cfg_dict() when supplied through it.
cfg["components"] = synthesize_missing_openings(
    cfg["components"],
    building_type=cfg.get("building_type"),
    construction_period=cfg.get("construction_period"),
    country=cfg.get("country"),
    bldg_tabula_id=cfg.get("bldg_tabula_id"),
)
