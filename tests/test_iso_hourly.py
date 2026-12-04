"""Tests for the direct ISO 13790 Annex C.4 hourly solver."""
from __future__ import annotations

import numpy as np
import pytest

from buem.thermal.iso_hourly import Network5R1C, solve_hourly

# Medium-class dwelling of 100 m² (kW/K, kWh/K): A_m = 2.5 A_f, A_t = 4.5 A_f.
NET = Network5R1C(
    H_ve=0.08, H_is=3.45e-3 * 450, H_w=0.06, H_ms=9.1e-3 * 250, H_em=0.12,
    C_m=165.0 * 100 / 3600,
)
N = 24 * 60


def _flat(value: float, n: int = N) -> np.ndarray:
    return np.full(n, float(value))


@pytest.mark.parametrize("scheme", ["cn", "euler"])
def test_steady_heating_equals_network_conductance(scheme):
    """Constant 0 °C outside, no gains, 20 °C set-point: the steady load is
    the network's air-to-exterior conductance times 20 K."""
    zeros = _flat(0.0)
    r = solve_hourly(NET, zeros, zeros, zeros, _flat(0.0), _flat(20.0), _flat(26.0),
                     scheme=scheme)
    expected = NET.steady_conductance() * 20.0
    assert r.Q_HC[-1] == pytest.approx(expected, rel=1e-6)
    assert np.allclose(r.T_air, 20.0)


@pytest.mark.parametrize("scheme", ["cn", "euler"])
def test_dead_band_hours_have_zero_load(scheme):
    """Outside air inside the band and no gains: the zone floats, no load."""
    zeros = _flat(0.0)
    r = solve_hourly(NET, zeros, zeros, zeros, _flat(22.0), _flat(20.0), _flat(26.0),
                     scheme=scheme)
    assert np.all(r.Q_HC == 0.0)
    assert r.T_air[-1] == pytest.approx(22.0, abs=1e-6)


def test_cooling_is_negative_and_holds_upper_bound():
    zeros = _flat(0.0)
    r = solve_hourly(NET, zeros, zeros, zeros, _flat(32.0), _flat(20.0), _flat(26.0))
    assert np.all(r.Q_HC <= 0.0)
    assert np.allclose(r.T_air, 26.0)


def _daily_cycle() -> tuple[np.ndarray, ...]:
    t = np.arange(N)
    T_e = 5.0 + 6.0 * np.sin(2 * np.pi * (t % 24 - 9) / 24) + 4.0 * np.sin(2 * np.pi * t / N)
    sol = np.clip(np.sin(2 * np.pi * (t % 24 - 6) / 24), 0, None) * 1.5
    return 0.15 + 0.0 * t, 0.5 * sol, 0.5 * sol, T_e


def test_periodic_start_reproduces_end_state():
    phi_ia, phi_st, phi_m, T_e = _daily_cycle()
    r = solve_hourly(NET, phi_ia, phi_st, phi_m, T_e, _flat(20.0), _flat(26.0))
    assert r.T_m_end[-1] == pytest.approx(r.T_m_start, abs=1e-3)
    assert r.passes <= 5


def test_warmup_converges_to_periodic_solution():
    """A month of warm-up from a poor initial guess reproduces the periodic
    result; no warm-up does not."""
    phi_ia, phi_st, phi_m, T_e = _daily_cycle()
    args = (NET, phi_ia, phi_st, phi_m, T_e, _flat(20.0), _flat(26.0))
    ref = solve_hourly(*args).Q_HC.sum()
    cold = solve_hourly(*args, initial=5.0).Q_HC.sum()
    warm = solve_hourly(*args, initial=5.0, warmup_hours=30 * 24).Q_HC.sum()
    assert abs(warm - ref) / ref < 1e-4
    assert abs(cold - ref) / ref > 1e-3


def test_cn_and_euler_agree_for_slow_mass():
    """With a large capacity the integration scheme hardly matters."""
    heavy = Network5R1C(**{**NET.__dict__, "C_m": NET.C_m * 20})
    phi_ia, phi_st, phi_m, T_e = _daily_cycle()
    args = (heavy, phi_ia, phi_st, phi_m, T_e, _flat(20.0), _flat(26.0))
    cn = solve_hourly(*args, scheme="cn").Q_HC.sum()
    eu = solve_hourly(*args, scheme="euler").Q_HC.sum()
    assert eu == pytest.approx(cn, rel=0.01)


def test_unknown_scheme_rejected():
    zeros = _flat(0.0, 24)
    with pytest.raises(ValueError):
        solve_hourly(NET, zeros, zeros, zeros, zeros, _flat(20.0, 24), _flat(26.0, 24),
                     scheme="rk4")
