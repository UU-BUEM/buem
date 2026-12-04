"""Add EN ISO 6946 surface resistances to the opaque U columns of a Dutch
TABULA region table (``tabula.csv``).

The Dutch TABULA export states wall, roof and floor U as 1/Rc, where Rc is
the construction resistance of the Bouwbesluit series. The thermal
transmittance also includes the surface resistances,
U = 1 / (R_si + Rc + R_se), with R_si + R_se = 0.17 (wall), 0.14 (roof)
and 0.21 (floor) m²K/W (``tabula_helpers.OPAQUE_SURFACE_RESISTANCE``).

Only the converted tokens change; quoting and line endings are kept. A
table is recognised as already converted when no wall U exceeds
1/(0.15 + 0.17), the highest value a converted table can hold, and is then
left unchanged, so running the script twice is safe.

Usage::

    python scripts/nl_tabula_surface_resistance.py         src/buem/data/buildings/netherlands/Loenen/tabula.csv
"""
import re
import sys
from pathlib import Path

RS = {"U_Wall_1": 0.17, "U_Wall_2": 0.17, "U_Wall_3": 0.17,
      "U_Roof_1": 0.14, "U_Roof_2": 0.14, "U_Floor_1": 0.21, "U_Floor_2": 0.21}
TOKEN = re.compile(r'"(?:[^"]|"")*"|[^,]*')


def tokens(line):
    out, pos = [], 0
    while True:
        m = TOKEN.match(line, pos)
        out.append(m.group(0))
        pos = m.end()
        if pos >= len(line) or line[pos] != ",":
            return out
        pos += 1


for path in map(Path, sys.argv[1:]):
    raw = path.read_bytes().decode("ascii")
    nl = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(nl)
    header = [t.strip('"') for t in tokens(lines[0])]
    idx = {c: header.index(c) for c in RS}
    walls = [float(tokens(ln)[idx["U_Wall_1"]].strip('"')) for ln in lines[1:] if ln]
    if max(walls) <= 1.0 / (0.15 + RS["U_Wall_1"]) + 1e-6:
        print(f"{path}: already includes surface resistances, unchanged")
        continue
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
    print(f"{path}: {changed} values changed")
