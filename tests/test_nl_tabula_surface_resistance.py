"""scripts/nl_tabula_surface_resistance.py: conversion and its marker."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "nl_tabula_surface_resistance",
    Path(__file__).resolve().parents[1] / "scripts" / "nl_tabula_surface_resistance.py",
)
script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(script)

HEADER = "id,U_Wall_1,U_Wall_2,U_Wall_3,U_Roof_1,U_Roof_2,U_Floor_1,U_Floor_2"


def _table(tmp_path: Path, wall_rc: float) -> Path:
    path = tmp_path / "tabula.csv"
    u = 1.0 / wall_rc
    path.write_text(f"{HEADER}\n1,{u},0,0,{u},0,{u},0\n", encoding="ascii")
    return path


def _wall_u(path: Path) -> float:
    return float(path.read_text(encoding="ascii").splitlines()[1].split(",")[1])


def test_unambiguous_raw_table_is_converted_once(tmp_path):
    path = _table(tmp_path, wall_rc=0.19)  # U 5.26: only possible unconverted
    assert script.main([str(path)]) == 0
    assert _wall_u(path) == pytest.approx(1.0 / (0.19 + 0.17), rel=1e-5)
    assert script.marker_path(path).exists()
    assert script.main([str(path)]) == 0  # marker: unchanged
    assert _wall_u(path) == pytest.approx(1.0 / (0.19 + 0.17), rel=1e-5)


def test_ambiguous_table_is_refused(tmp_path):
    path = _table(tmp_path, wall_rc=1.3)  # U 0.77: raw or converted?
    assert script.main([str(path)]) == 1
    assert _wall_u(path) == pytest.approx(1.0 / 1.3)
    assert not script.marker_path(path).exists()


def test_explicit_raw_and_converted_flags(tmp_path):
    raw = _table(tmp_path, wall_rc=1.3)
    assert script.main(["--raw", str(raw)]) == 0
    assert _wall_u(raw) == pytest.approx(1.0 / (1.3 + 0.17), rel=1e-5)

    other = tmp_path / "other"
    other.mkdir()
    done = _table(other, wall_rc=1.3)
    assert script.main(["--converted", str(done)]) == 0
    assert _wall_u(done) == pytest.approx(1.0 / 1.3)
    assert script.marker_path(done).exists()
