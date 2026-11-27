"""Push server resources/data/*.json TextAssets into the OverField YooAsset bundle.

Shared by wishing-tree / gacha-ball (and other PBStaticConfigure tables).
"""

from __future__ import annotations

import json
import re
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_ROOT = Path(__file__).resolve().parents[1]
BUNDLE_DIR = (
    REPO_ROOT
    / "OverField"
    / "launcher_Data"
    / "StreamingAssets"
    / "yoo"
    / "DefaultPackage"
)
DATA_DIR = SERVER_ROOT / "resources" / "data"


def find_textasset_bundle(asset_name: str) -> Path:
    """Locate the YooAsset bundle that owns `<asset_name>.bytes`."""
    man = next(BUNDLE_DIR.glob("PackageManifest_DefaultPackage_*.bytes"))
    blob = man.read_bytes()
    pat = re.escape(asset_name.encode()) + rb"\.bytes\x00\x00\x01\x00\x04\x00main(.{4})"
    m = re.search(pat, blob, re.S)
    if not m:
        raise FileNotFoundError(f"{asset_name}.bytes not in PackageManifest")
    idx = struct.unpack("<I", m.group(1))[0]
    hashes = [h.group(1).decode() for h in re.finditer(rb"\x20\x00([0-9a-f]{32})", blob)]
    if idx >= len(hashes):
        raise RuntimeError(f"bundle index {idx} out of range for {asset_name}")
    path = BUNDLE_DIR / f"{hashes[idx]}.bundle"
    if not path.exists():
        raise FileNotFoundError(path)
    return path


def json_to_cfg_bytes(stem: str, data: dict) -> bytes:
    """Serialize JSON dict to All{Stem}Datas protobuf bytes via cfg.proto."""
    from google.protobuf import (
        descriptor_pb2,
        descriptor_pool,
        json_format,
        message_factory,
    )

    with tempfile.TemporaryDirectory(prefix="of-cfg-") as tmp:
        desc_path = Path(tmp) / "cfg.desc"
        subprocess.check_call(
            [
                "protoc",
                f"--descriptor_set_out={desc_path}",
                "--include_imports",
                "-I",
                str(SERVER_ROOT / "proto"),
                str(SERVER_ROOT / "proto" / "cfg.proto"),
            ]
        )
        fds = descriptor_pb2.FileDescriptorSet()
        fds.ParseFromString(desc_path.read_bytes())
        pool = descriptor_pool.DescriptorPool()
        for fd in fds.file:
            pool.Add(fd)
        msg_name = f"All{stem}Datas"
        desc = pool.FindMessageTypeByName(msg_name)
        cls = message_factory.GetMessageClass(desc)
        msg = cls()
        json_format.Parse(json.dumps(data), msg, ignore_unknown_fields=True)
        return msg.SerializeToString()


def sync_json_to_client(
    stem: str,
    data: Optional[dict] = None,
    *,
    json_path: Optional[Path] = None,
) -> dict:
    """Write `<stem>.json` into the client TextAsset named `stem`.

    Returns stats including bundle path and backup path.
    """
    import UnityPy

    path = json_path or (DATA_DIR / f"{stem}.json")
    if data is None:
        data = json.loads(path.read_text(encoding="utf-8"))
    payload = json_to_cfg_bytes(stem, data)
    bundle_path = find_textasset_bundle(stem)
    bak = bundle_path.with_suffix(bundle_path.suffix + ".bak")
    if not bak.exists():
        bak.write_bytes(bundle_path.read_bytes())

    env = UnityPy.load(str(bundle_path))
    found = False
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        asset = obj.read()
        name = getattr(asset, "m_Name", None) or getattr(asset, "name", None)
        if name != stem:
            continue
        asset.m_Script = payload.decode("utf-8", "surrogateescape")
        asset.save()
        found = True
        break
    if not found:
        raise RuntimeError(f"{stem} TextAsset not found in {bundle_path.name}")
    with open(bundle_path, "wb") as f:
        f.write(env.file.save())
    return {
        "stem": stem,
        "bundle": str(bundle_path),
        "backup": str(bak),
        "bytes": len(payload),
        "scope": "client",
    }
