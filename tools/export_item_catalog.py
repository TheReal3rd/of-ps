#!/usr/bin/env python3
"""Export item_id ↔ name TSV for admins (browse / grep offline)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os_chdir = __import__("os").chdir
os_chdir(ROOT)

from utils.res_loader import init as res_init  # noqa: E402
from utils.item_catalog import export_tsv_lines  # noqa: E402


def main() -> None:
    res_init()
    out = ROOT / "resources" / "item_id_names.tsv"
    lines = list(export_tsv_lines())
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {len(lines) - 1} items -> {out}")


if __name__ == "__main__":
    main()
