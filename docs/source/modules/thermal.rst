thermal — 5R1C Thermal Model
============================

:Source: ``buem/thermal/model_buem.py``, ``buem/thermal/iso_hourly.py``

Purpose
-------

Implements the simple hourly method of **EN ISO 13790:2008, Annex C**: the
5R1C (five-resistor, one-capacitor) thermal network of one zone. Given a
building envelope, weather and occupancy it computes the hourly heating and
cooling need and the zone temperatures over a year.

This is the ISO 13790 method, not the hourly method of its successor
EN ISO 52016-1:2017, which uses a different, multi-node network (one set of
nodes per construction element).

5R1C Network
------------

Three temperature nodes are connected by thermal conductances:

- **θ_air** — interior air
- **θ_s** — central (star) node of the internal surfaces
- **θ_m** — thermal mass

External air temperature **θ_e** (from weather) and the heating/cooling
power **Φ_HC** close the network. Conductances [kW/K]:

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Conductance
     - Definition
   * - ``H_ve``
     - :math:`\rho c\,V\,(n_{inf} + n_{use}(1-\eta_{ve,rec}))`, with
       :math:`V = A_{ref} h_{room}`; heat recovery acts on the use-related air
       change only (TABULA, ISO 13790 §9.3)
   * - ``H_tr,is``
     - :math:`h_{is} A_{at}`, :math:`h_{is} = 3.45` W/(m²K),
       :math:`A_{at} = 4.5\,A_f` (§7.2.2.2)
   * - ``H_tr,w``
     - :math:`\sum b_{tr} U_w A_w` of the windows
   * - ``H_tr,op``
     - :math:`\sum b_{tr} U A` of walls, roofs, floors and doors, plus the
       thermal-bridge surcharge :math:`\Delta U_{tb} \sum b_{tr} A`
       (``delta_U_tb``, TABULA)
   * - ``H_tr,ms``
     - :math:`h_{ms} A_m`, :math:`h_{ms} = 9.1` W/(m²K), :math:`A_m` from the
       thermal class (Table 12: 2.5, 2.5, 2.5, 3.0, 3.5 :math:`\times A_f`)
   * - ``H_tr,em``
     - :math:`1/(1/H_{tr,op} - 1/H_{tr,ms})` (§12.2.2), so that the path
       from the surface node through the mass reproduces
       :math:`H_{tr,op}`; ``h_tr_em_method="direct"`` uses
       :math:`H_{tr,op}`
   * - ``C_m``
     - :math:`c_m A_f`; TABULA's ``c_m`` [Wh/(m²K)] is converted to kJ/(m²K)

Each element's own temperature-adjustment factor :math:`b_{tr}` is used (0.5
for a ground floor over a crawl space, 0 for a party wall).

The mass node is integrated with the Crank–Nicolson scheme of Eq. C.4
(``mass_scheme="cn"``, default) or forward Euler (``"euler"``). The year is
periodic: the mass temperature at the start equals that at the end, so no
initial temperature is assumed.

**Steady-state property.** :math:`H_{tr,is}` lies in series with the whole
envelope. With the air temperature held, the steady-state loss is therefore
below :math:`\sum b_{tr} U A + H_{ve}` (about 80 % for a poorly insulated
dwelling); with the operative temperature held it is close to it (about
96 %). This is a property of the standard's network, and the main reason the
choice of controlled temperature changes the heating need.

Gain Distribution (ISO 13790 §C.2)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Internal and solar gains are split across nodes:

.. math::

   \phi_{ia} &= 0.5\,\phi_{int} \\
   \phi_{st} &= \left(1 - \frac{A_m}{A_{at}} - \frac{H_{tr,w}}{9.1\,A_{at}}\right)(0.5\,\phi_{int} + \phi_{sol}) \\
   \phi_m    &= \frac{A_m}{A_{at}}\,(0.5\,\phi_{int} + \phi_{sol})

Internal gains :math:`\phi_{int}` are the occupants' heat (``Q_ig``) plus the
electricity used in the building (``elecLoad``), all of which ends up as
heat. Both come from the ``occupancy`` package.

Solar Gains
~~~~~~~~~~~

Plane-of-array (POA) irradiance per surface element is computed with
**pvlib** (isotropic-sky diffuse model).

- **Windows** (§11.3.3): :math:`F_{sh} \, g_{gl,n} F_w (1-F_f) A_w I_{sol}`
- **Opaque elements** (§11.3.4): :math:`F_{sh} \, \alpha R_{se} U A \, I_{sol}`
- **Thermal radiation to the sky** (§11.3.5), subtracted from every exterior
  window, wall, door and roof:
  :math:`F_r R_{se} U A \, h_r \Delta\theta_{er}`, with :math:`F_r` = 0.5
  (vertical) or 1 (horizontal), :math:`h_r = 5\varepsilon`,
  :math:`\Delta\theta_{er} = 11` K.

Solution Methods
----------------

``sim_model(method=...)`` or ``cfg["solve_method"]``:

**Direct ISO 13790 solve (``"iso"``, default)** — the hour-by-hour procedure
of Annex C.4 (:mod:`buem.thermal.iso_hourly`), no optimisation. For each hour
it computes the controlled temperature without heating or cooling and, if it
lies outside the comfort band, the power that holds it at the violated
set-point. The start-of-year mass temperature comes from repeating the year
until it is periodic.

**LP (``"lp"``)** — the same year as one linear programme, minimising
:math:`\sum |\Phi_{HC}|` subject to the network equations and the comfort band
(CVXPY, CLARABEL with OSQP fallback). The dead band has one causal solution,
so both methods return the same loads (to about :math:`10^{-8}`). Kept for
verification and for summer window ventilation (``n_air_window_max > 0``),
which only the LP formulates; such runs use the LP automatically.

**MILP (``"milp"``, experimental)** — the LP with heating and cooling as
separate non-negative variables and a binary per hour forbidding both at
once. Same network equations and loads as the LP; solved with a MILP solver
available to CVXPY (HiGHS, Gurobi, CBC, GLPK_MI, SCIP) or PuLP + CBC.

Positive :math:`\Phi_{HC}` = heating, negative = cooling. None of the paths
selects Gurobi by itself; see :ref:`gurobi-setup`.

Available power (ISO 13790 C.4.3)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default the heating and cooling power is unlimited, which gives the energy
need. ``max_heating_power`` (kW, or ``"design"`` for the design heat load)
and ``max_cooling_power`` (kW) limit it in the direct solve: in an hour that
needs more, the limit is delivered and the zone temperature leaves the band,
for example during the reheat after a setback.

The design heat load (``calcDesignHeatLoad``) is
:math:`H_{tot}(20\,°C - \theta_{e,design})` (EN 12831-1 form, no reheat
allowance), with the national design outdoor temperature ``design_T_min``
(NL −10 °C; −12 °C where no national value is set).

Comfort Bounds & Setback
~~~~~~~~~~~~~~~~~~~~~~~~

Defaults follow EN 16798-1:2019 Table B.2, category II residential: heating to
20 °C and cooling above 26 °C, both as operative temperature
(``comfort_control="operative"``, :math:`0.3\,\theta_{air} + 0.7\,\theta_s`,
Eq. C.11), with the ``night_and_away`` setback profile lowering the heating
set-point by up to 4 K in proportion to the share of occupants asleep or away.
``comfort_control="air"`` controls the air temperature instead.

Intermittent heating is represented by these hourly set-points (§13.2.1).
TABULA's intermittency factor ``F_red_htr`` belongs to the seasonal method
(§13.2.2) and is not applied to the hourly solve by the building mappers; set
explicitly, it scales all transmission conductances.

``comfortT_lb``/``comfortT_ub`` accept a scalar or a per-hour ``pd.Series``;
an explicit hourly ``comfortT_lb`` takes precedence over the setback profile.
``heating_limit_T`` (optional) lowers the heating set-point to 5 °C frost
protection on days whose mean outdoor temperature exceeds the limit.

Key Methods
-----------

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Method
     - Role
   * - ``_initEnvelop()``
     - Parse ``components`` → conductances **H** [kW/K], incl. thermal bridges and ventilation
   * - ``_init5R1C()``
     - Network parameters (A_f, A_m, C_m, H_is, H_ms); solar-gain profiles via pvlib
   * - ``_calcRadiation()``
     - POA irradiance per element (kW/m²)
   * - ``prepare()``
     - Validate, build the network and the 3n × 4n equality system
   * - ``sim_model()``
     - Solve with the direct method, the LP or the MILP
   * - ``calcDesignHeatLoad()``
     - Design heat load [kW]
   * - ``_readResults()``
     - Populate ``detailedResults`` (loads, temperatures, gains)
