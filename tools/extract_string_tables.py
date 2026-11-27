#!/usr/bin/env python3
"""Extract official String_* language tables from the OverField client YooAsset bundle.

Writes String_English.json (and other locales) into resources/data/ for item_catalog.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
BUNDLE_DIR = (
    REPO
    / "OverField"
    / "launcher_Data"
    / "StreamingAssets"
    / "yoo"
    / "DefaultPackage"
)
OUT_DATA = ROOT / "resources" / "data"
WANTED = (
    "String_English",
    "String_Simplified",
    "String_Traditional",
    "String_Japanese",
    "String_Korea",
)


def _find_string_bundle() -> Path:
    """Locate the UnityFS bundle that contains String_English via the Yoo manifest."""
    import re
    import struct

    man = next(BUNDLE_DIR.glob("PackageManifest_DefaultPackage_*.bytes"))
    data = man.read_bytes()
    m = re.search(
        rb"String_English\.bytes\x00\x00\x01\x00\x04\x00main(.{4})",
        data,
        re.S,
    )
    if not m:
        raise FileNotFoundError("String_English.bytes not referenced in PackageManifest")
    idx = struct.unpack("<I", m.group(1))[0]
    hashes = [h.group(1).decode() for h in re.finditer(rb"\x20\x00([0-9a-f]{32})", data)]
    if idx >= len(hashes):
        raise RuntimeError(f"bundle index {idx} out of range ({len(hashes)} hashes)")
    path = BUNDLE_DIR / f"{hashes[idx]}.bundle"
    if not path.exists():
        raise FileNotFoundError(path)
    return path


def main() -> None:
    try:
        import UnityPy
    except ImportError:
        print("UnityPy required: pip install UnityPy", file=sys.stderr)
        sys.exit(1)

    bundle = _find_string_bundle()
    print(f"Using bundle {bundle.name}")

    with tempfile.TemporaryDirectory(prefix="of-strings-") as tmp:
        tmp_path = Path(tmp)
        env = UnityPy.load(str(bundle))
        found = set()
        for obj in env.objects:
            if obj.type.name != "TextAsset":
                continue
            data = obj.read()
            name = getattr(data, "m_Name", None) or getattr(data, "name", None)
            if name not in WANTED:
                continue
            raw = data.m_Script
            if isinstance(raw, str):
                raw = raw.encode("utf-8", errors="surrogateescape")
            else:
                raw = bytes(raw)
            (tmp_path / f"{name}.bytes").write_bytes(raw)
            found.add(name)
            print(f"  extracted {name} ({len(raw)} bytes)")
        missing = [n for n in WANTED if n not in found]
        if missing:
            raise RuntimeError(f"missing TextAssets: {missing}")

        desc = tmp_path / "cfg.desc"
        subprocess.check_call(
            [
                "protoc",
                f"--descriptor_set_out={desc}",
                "--include_imports",
                "-I",
                str(ROOT / "proto"),
                str(ROOT / "proto" / "cfg.proto"),
            ]
        )
        OUT_DATA.mkdir(parents=True, exist_ok=True)
        subprocess.check_call(
            [
                sys.executable,
                str(ROOT / "tools" / "parse_bytes_to_json.py"),
                "--desc",
                str(desc),
                "--indir",
                str(tmp_path),
                "--outdir",
                str(OUT_DATA),
            ]
        )
    print(f"Wrote language JSONs to {OUT_DATA}")


if __name__ == "__main__":
    main()
