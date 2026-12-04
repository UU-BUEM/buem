"""Summarise ``iso_conformance_study.py population`` against TABULA and CBS.

For each cumulative model step: total heating and cooling of the
residential stock, the change from the previous step, the ratio to the
TABULA seasonal method on the same envelope, and the building-count-
weighted ratio to CBS 85140NED measured heat per dwelling (2019) by
building type and construction era, computed as in
``scripts/compare_era_type_vs_cbs.py``.

The CBS reference values are read from an existing era table written by
that script (its ``cbs_heat`` column), so the summary needs no network
access.

Usage::

    python scripts/summarize_population_study.py \\
        validation/NL/tabula/iso_conformance/population_loenen.csv \\
        --cbs-table validation/NL/cbs/v5/loenen_v5_era_vs_cbs.csv \\
        --out validation/NL/tabula/iso_conformance/population_loenen_summary.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

IMPLAUSIBLE_M2_PER_DWELLING = 500.0
TABULA_REF = {"S0": "TABULA 1/Rc", "S1": "TABULA 1/Rc", "S2": "TABULA 1/Rc",
              "S3": "TABULA with Rs"}  # later steps: "TABULA with Rs+HR"


def load(path: Path, cbs_table: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = pd.read_csv(path)
    df = df[df["variant"] != "error"].copy()
    cbs = (pd.read_csv(cbs_table)[["type", "era", "cbs_heat"]]
           .drop_duplicates(["type", "era"])
           .rename(columns={"type": "building_type", "era": "construction_year_class"}))
    return df, cbs


def summarise(df: pd.DataFrame, cbs: pd.DataFrame) -> pd.DataFrame:
    wide_heat = df.pivot_table(index="building_feature_id", columns="variant", values="heat_kWh")
    wide_cool = df.pivot_table(index="building_feature_id", columns="variant", values="cool_kWh")
    info = (df.drop_duplicates("building_feature_id")
            .set_index("building_feature_id")[["building_type", "construction_year_class",
                                               "residential_units", "A_ref"]])
    units = info["residential_units"].fillna(1.0).where(lambda s: s > 0, 1.0)
    plausible = (info["A_ref"] / units) <= IMPLAUSIBLE_M2_PER_DWELLING
    ref = info.reset_index().merge(cbs, how="left").set_index("building_feature_id")["cbs_heat"]
    cbs_ok = plausible & ref.notna()

    steps = sorted(v for v in wide_heat.columns if v.startswith("S"))
    rows, prev = [], None
    for step in steps:
        heat = wide_heat[step]
        tab = wide_heat[TABULA_REF.get(step.split()[0], "TABULA with Rs+HR")]
        per_dw = heat / units
        rows.append({
            "step": step,
            "buildings": int(heat.notna().sum()),
            "heating_MWh": heat.sum() / 1e3,
            "heating_change_pct": None if prev is None else 100 * (heat.sum() / prev - 1),
            "cooling_MWh": wide_cool[step].sum() / 1e3,
            "buem_over_tabula": heat.sum() / tab.sum(),
            "buem_over_tabula_median": float((heat / tab).median()),
            "buem_over_cbs": per_dw[cbs_ok].sum() / ref[cbs_ok].sum(),
            "cbs_buildings": int(cbs_ok.sum()),
        })
        prev = heat.sum()
    return pd.DataFrame(rows)


def by_era(df: pd.DataFrame, cbs: pd.DataFrame, steps: list[str]) -> pd.DataFrame:
    """BuEM / CBS by building type and era for the chosen steps."""
    info = df.drop_duplicates("building_feature_id").set_index("building_feature_id")
    units = info["residential_units"].fillna(1.0).where(lambda s: s > 0, 1.0)
    out = info[["building_type", "construction_year_class"]].copy()
    out = out[(info["A_ref"] / units) <= IMPLAUSIBLE_M2_PER_DWELLING]
    for step in steps:
        h = df[df["variant"] == step].set_index("building_feature_id")["heat_kWh"]
        out[step] = (h / units).reindex(out.index)
    g = out.groupby(["building_type", "construction_year_class"]).agg(
        n=(steps[0], "size"), **{s: (s, "mean") for s in steps}).reset_index()
    g = g.merge(cbs, how="inner")
    for step in steps:
        g[step + " / CBS"] = (g[step] / g["cbs_heat"]).round(2)
    return g


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", type=Path)
    ap.add_argument("--cbs-table", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    df, cbs = load(args.results, args.cbs_table)
    table = summarise(df, cbs)
    with pd.option_context("display.width", 200, "display.float_format", "{:.2f}".format):
        print(table.to_string(index=False))
        steps = table["step"].tolist()
        era = by_era(df, cbs, [steps[0], steps[4], steps[7]])
        print()
        print(era.to_string(index=False))
    if args.out:
        table.to_csv(args.out, index=False)
        era.to_csv(args.out.with_name(args.out.stem + "_by_era.csv"), index=False)
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
