"""Add EN ISO 6946 surface resistances to the opaque U columns of a Dutch
TABULA region table (``tabula.csv``).

The Dutch TABULA export states wall, roof and floor U as 1/Rc, where Rc is
the construction resistance of the Bouwbesluit series. The thermal
transmittance also includes the surface resistances,
U = 1 / (R_si + Rc + R_se), with R_si + R_se = 0.17 (wall), 0.14 (roof)
and 0.21 (floor) m²K/W (``tabula_helpers.OPAQUE_SURFACE_RESISTANCE``).

Only the converted tokens change; quoting and line endings are kept. A
converted table gets a marker file beside it
(``tabula.csv.surface_resistances``), and a table with a marker is left
unchanged, so running the script twice is safe.

Without a marker the values alone do not always tell whether a table is
converted. A wall U above 1/(0.15 + 0.17) can only come from an
unconverted table (no realistic wall has Rc < 0.15), so such a table is
converted. Otherwise the script stops and asks: pass ``--raw`` to convert
it, or ``--converted`` to only record that it already is.

Usage::

    python scripts/nl_tabula_surface_resistance.py src/buem/data/buildings/netherlands/Loenen/tabula.csv
    python scripts/nl_tabula_surface_resistance.py --converted path/to/tabula.csv
"""
import argparse
import re
import sys
from pathlib import Path

RS = {"U_Wall_1": 0.17, "U_Wall_2": 0.17, "U_Wall_3": 0.17,
      "U_Roof_1": 0.14, "U_Roof_2": 0.14, "U_Floor_1": 0.21, "U_Floor_2": 0.21}
TOKEN = re.compile(r'"(?:[^"]|"")*"|[^,]*')
#: Highest wall U a converted table can hold (Rc >= 0.15).
CONVERTED_WALL_U_MAX = 1.0 / (0.15 + RS["U_Wall_1"])
MARKER_SUFFIX = ".surface_resistances"


def tokens(line):
    out, pos = [], 0
    while True:
        m = TOKEN.match(line, pos)
        out.append(m.group(0))
        pos = m.end()
        if pos >= len(line) or line[pos] != ",":
            return out
        pos += 1


def marker_path(path: Path) -> Path:
    return path.with_name(path.name + MARKER_SUFFIX)


def write_marker(path: Path) -> None:
    marker_path(path).write_text(
        "Opaque U columns of this table include EN ISO 6946 surface resistances "
        "(scripts/nl_tabula_surface_resistance.py).\n",
        encoding="ascii",
    )


def convert(path: Path) -> int:
    raw = path.read_bytes().decode("ascii")
    nl = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(nl)
    header = [t.strip('"') for t in tokens(lines[0])]
    idx = {c: header.index(c) for c in RS}
    changed = 0
    for i in range(1, len(lines)):
        if not lines[i]:
            continue
        t = tokens(lines[i])
        assert len(t) == len(header), (path, i, len(t), len(header))
        for col, j in idx.items():
            tok = t[j]
            quoted = tok.startswith('"')
            v = tok.strip('"')
            if v in ("", "NULL") or float(v) <= 0:
                continue
            new = f"{1.0 / (1.0 / float(v) + RS[col]):.6f}"
            t[j] = f'"{new}"' if quoted else new
            changed += 1
        lines[i] = ",".join(t)
    path.write_bytes(nl.join(lines).encode("ascii"))
    return changed


def max_wall_u(path: Path) -> float:
    lines = [ln for ln in path.read_bytes().decode("ascii").splitlines() if ln]
    header = [t.strip('"') for t in tokens(lines[0])]
    j = header.index("U_Wall_1")
    values = [tokens(ln)[j].strip('"') for ln in lines[1:]]
    return max(float(v) for v in values if v not in ("", "NULL"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tables", nargs="+", type=Path)
    state = parser.add_mutually_exclusive_group()
    state.add_argument("--raw", action="store_true", help="the tables are unconverted: convert them")
    state.add_argument("--converted", action="store_true",
                       help="the tables are already converted: only write the marker")
    args = parser.parse_args(argv)

    status = 0
    for path in args.tables:
        if marker_path(path).exists():
            print(f"{path}: marked as converted, unchanged")
            continue
        if args.converted:
            write_marker(path)
            print(f"{path}: marker written, values unchanged")
            continue
        if not args.raw and max_wall_u(path) <= CONVERTED_WALL_U_MAX + 1e-6:
            print(f"{path}: cannot tell whether surface resistances are included "
                  "(no marker, no wall U above "
                  f"{CONVERTED_WALL_U_MAX:.3f}); rerun with --raw or --converted",
                  file=sys.stderr)
            status = 1
            continue
        changed = convert(path)
        write_marker(path)
        print(f"{path}: {changed} values changed, marker written")
    return status


if __name__ == "__main__":
    sys.exit(main())
