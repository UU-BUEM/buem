"""Direct hourly solution of the ISO 13790 5R1C network (Annex C.4).

The simple hourly method of EN ISO 13790 needs no optimisation: for every
hour it computes the air temperature the building would reach without
heating or cooling, and only if that temperature lies outside the set-point
band does it compute the heating or cooling power that holds the air at the
violated set-point. The three node equations are linear in the node
temperatures and in the delivered power, so this power follows exactly from
one linear solve per hour (the standard's interpolation between zero and a
10 W/m² test load is exact for the same reason).

Node equations for hour *t*, with :math:`\\theta_m^-` the mass temperature at
the start of the hour and :math:`\\theta_m^+` at its end:

.. math::

    (H_{is}+H_{ve})\\,\\theta_{air} - H_{is}\\,\\theta_s
        &= \\varphi_{ia} + H_{ve}\\theta_e + \\Phi_{HC} \\\\
    (H_{is}+H_{ms}+H_{w})\\,\\theta_s - H_{is}\\,\\theta_{air} - H_{ms}\\,\\bar\\theta_m
        &= \\varphi_{st} + H_{w}\\theta_e \\\\
    \\frac{C_m}{\\Delta t}(\\theta_m^+ - \\theta_m^-)
        &= \\varphi_m + H_{ms}(\\theta_s - \\bar\\theta_m) + H_{em}(\\theta_e - \\bar\\theta_m)

The mass node is integrated with one of two schemes:

``"cn"`` (Crank-Nicolson, ISO 13790 Eq. C.4-C.6)
    :math:`\\bar\\theta_m = (\\theta_m^- + \\theta_m^+)/2`. Second order and
    unconditionally stable.
``"euler"`` (explicit / forward Euler)
    :math:`\\bar\\theta_m = \\theta_m^-`. First order; the update factor
    :math:`1 - \\Delta t (H_{ms}+H_{em})/C_m` turns negative, and the mass
    temperature oscillates, when :math:`C_m/\\Delta t < H_{ms}+H_{em}`.

Stepping forward needs the mass temperature at the start of the simulated
period. EN ISO 13790 removes this assumption by simulating the year more
than once, the second pass starting from the state the first one ended in.
:func:`solve_hourly` offers that (``initial="periodic"``, repeated until the
end-of-year state reproduces the start state, i.e. the periodic solution)
and a cheaper warm-up over the last hours of the period
(``warmup_hours``), whose residual influence decays as
:math:`e^{-t/\\tau}` with the building time constant :math:`\\tau`.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

SCHEMES = ("cn", "euler")


@dataclass
class Network5R1C:
    """Conductances [kW/K], capacity [kWh/K] and step [h] of one zone."""

    H_ve: float
    H_is: float
    H_w: float
    H_ms: float
    H_em: float
    C_m: float
    dt: float = 1.0

    def time_constant_h(self) -> float:
        """Steady-state time constant C_m / H_tot of the zone [h]."""
        return self.C_m / self.steady_conductance()

    def steady_conductance(self) -> float:
        """Air-to-exterior conductance of the network in steady state [kW/K]."""
        opaque = 1.0 / (1.0 / self.H_ms + 1.0 / self.H_em) if self.H_em > 0 else 0.0
        return self.H_ve + 1.0 / (1.0 / self.H_is + 1.0 / (self.H_w + opaque))


@dataclass
class HourlyResult:
    T_air: np.ndarray
    T_s: np.ndarray
    T_m: np.ndarray        # node value used during each hour (mean for CN)
    T_m_end: np.ndarray    # mass state at the end of each hour
    Q_HC: np.ndarray       # >0 heating, <0 cooling [kW]
    passes: int
    T_m_start: float


def _system(net: Network5R1C, scheme: str) -> tuple[np.ndarray, float]:
    """Constant 3x3 matrix of the node equations in (θ_air, θ_s, θ̄_m) and
    the coefficient multiplying θ_m^- in the mass row's right-hand side."""
    c = net.C_m / net.dt
    if scheme == "cn":
        mass = [0.0, -net.H_ms, 2.0 * c + net.H_ms + net.H_em]
        k_prev = 2.0 * c
    elif scheme == "euler":
        # θ̄_m = θ_m^- is known; the third row then just restates it.
        mass = [0.0, 0.0, 1.0]
        k_prev = 1.0
    else:
        raise ValueError(f"scheme must be one of {SCHEMES}, got {scheme!r}")
    M = np.array([
        [net.H_is + net.H_ve, -net.H_is, 0.0],
        [-net.H_is, net.H_is + net.H_ms + net.H_w, -net.H_ms],
        mass,
    ])
    return M, k_prev


def _one_pass(net, scheme, w_air, Minv, k_prev, series, Tm0, q_heat_max=np.inf, q_cool_max=np.inf):
    phi_ia, phi_st, phi_m, T_e, lb, ub = series
    n = len(T_e)
    T_air = np.empty(n)
    T_s = np.empty(n)
    T_mbar = np.empty(n)
    T_mend = np.empty(n)
    Q = np.empty(n)
    (a00, a01, a02), (a10, a11, a12), (a20, a21, a22) = Minv.tolist()
    w_s = 1.0 - w_air
    # Controlled temperature θ_c = w_air θ_air + w_s θ_s = r · b + k Φ.
    r0, r1, r2 = w_air * a00 + w_s * a10, w_air * a01 + w_s * a11, w_air * a02 + w_s * a12
    k = r0
    c = net.C_m / net.dt
    H_ms, H_em, H_ve, H_w = net.H_ms, net.H_em, net.H_ve, net.H_w
    tm = float(Tm0)
    for t in range(n):
        te = T_e[t]
        b0 = phi_ia[t] + H_ve * te
        b1 = phi_st[t] + H_w * te
        if scheme == "cn":
            b2 = phi_m[t] + H_em * te + k_prev * tm
        else:
            b2 = tm
        tc = r0 * b0 + r1 * b1 + r2 * b2
        if tc < lb[t]:
            q = (lb[t] - tc) / k
        elif tc > ub[t]:
            q = (ub[t] - tc) / k
        else:
            q = 0.0
        # Available power (ISO 13790 C.4.3 step 5): beyond it the delivered
        # power is the limit and the zone temperature leaves the band.
        if q > q_heat_max:
            q = q_heat_max
        elif q < -q_cool_max:
            q = -q_cool_max
        b0 += q
        ta = a00 * b0 + a01 * b1 + a02 * b2
        ts = a10 * b0 + a11 * b1 + a12 * b2
        mbar = a20 * b0 + a21 * b1 + a22 * b2
        if scheme == "cn":
            tm_new = 2.0 * mbar - tm
        else:
            tm_new = tm + (phi_m[t] + H_ms * (ts - tm) + H_em * (te - tm)) / c
        T_air[t], T_s[t], T_mbar[t], T_mend[t], Q[t] = ta, ts, mbar, tm_new, q
        tm = tm_new
    return T_air, T_s, T_mbar, T_mend, Q


def solve_hourly(
    net: Network5R1C,
    phi_ia: np.ndarray,
    phi_st: np.ndarray,
    phi_m: np.ndarray,
    T_e: np.ndarray,
    T_lb: np.ndarray,
    T_ub: np.ndarray,
    *,
    scheme: str = "cn",
    w_air: float = 1.0,
    initial: str | float = "periodic",
    warmup_hours: int = 0,
    tol: float = 1e-4,
    max_passes: int = 20,
    max_heating: float | None = None,
    max_cooling: float | None = None,
) -> HourlyResult:
    """Simulate the period hour by hour with an ideal dead-band controller.

    Parameters
    ----------
    net
        Network parameters.
    phi_ia, phi_st, phi_m
        Gains to the air, surface and mass nodes [kW], per step.
    T_e, T_lb, T_ub
        External temperature and the lower/upper air set-points [°C].
    scheme
        Mass-node integration, ``"cn"`` (ISO 13790) or ``"euler"``.
    w_air
        Weight of the air temperature in the temperature held within
        ``[T_lb, T_ub]``; the remainder is the surface temperature
        (1.0: air temperature; 0.3: operative temperature, ISO 13790 Eq. C.11).
    initial
        ``"periodic"``: repeat the period, each pass starting from the
        previous pass's end state, until the start state changes by less
        than ``tol`` K (EN ISO 13790's repeated simulation, run to
        convergence). A number: the mass temperature at the start of the
        warm-up (or of the period when ``warmup_hours`` is 0).
    warmup_hours
        With a numeric ``initial``, simulate this many hours from the end
        of the period first (cyclic weather) and discard them.
    max_heating, max_cooling
        Available heating and cooling power [kW] (ISO 13790 C.4.3). In an
        hour that needs more, the limit is delivered and the controlled
        temperature falls below ``T_lb`` (rises above ``T_ub``). ``None``:
        unlimited, the energy-need assumption of the standard.
    """
    arrays = [np.asarray(a, dtype=float) for a in (phi_ia, phi_st, phi_m, T_e, T_lb, T_ub)]
    n = len(arrays[3])
    if any(len(a) != n for a in arrays):
        raise ValueError("All input series must have the same length.")
    M, k_prev = _system(net, scheme)
    Minv = np.linalg.inv(M)
    limits = (
        np.inf if max_heating is None else float(max_heating),
        np.inf if max_cooling is None else float(max_cooling),
    )
    if min(limits) < 0:
        raise ValueError("max_heating and max_cooling must be >= 0.")

    if initial == "periodic":
        tm0 = float(np.mean(arrays[4][:24]))
        passes = 0
        while True:
            passes += 1
            res = _one_pass(net, scheme, w_air, Minv, k_prev, arrays, tm0, *limits)
            tm_end = res[3][-1]
            if abs(tm_end - tm0) < tol or passes >= max_passes:
                break
            tm0 = tm_end
        start = tm0
    else:
        tm0 = float(initial)
        passes = 1
        if warmup_hours > 0:
            w = int(warmup_hours)
            reps = int(np.ceil(w / n))
            idx = np.arange(n * reps - w, n * reps) % n
            warm = [a[idx] for a in arrays]
            tm0 = _one_pass(net, scheme, w_air, Minv, k_prev, warm, tm0, *limits)[3][-1]
        start = tm0
        res = _one_pass(net, scheme, w_air, Minv, k_prev, arrays, tm0, *limits)
    T_air, T_s, T_mbar, T_mend, Q = res
    return HourlyResult(T_air, T_s, T_mbar, T_mend, Q, passes, start)
