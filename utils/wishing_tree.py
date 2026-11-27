"""Wishing Tree / 祈愿树 (BlessingTree) discovery, evergreen offers, extract & replace.

Schedule + node graphs live in resources/data/BlessingTree.json:
  - blessing_tree: timed offers (def_id, window, icon, shop, info id)
  - blessing_tree_info: node graph (cost Wish Stone 125 → rewards)

The client UI filters by opening/closing_time inside its YooAsset
BlessingTree.bytes TextAsset. Private servers should set
Config.BLESS_TREE_EVERGREEN_ALL and run
`tools/wishing_tree_banners.py sync-client` so both server JSON and the
client bundle show every tree.
"""

from __future__ import annotations

import copy
import json
import re
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.res_loader import res

DATA_PATH = Path(__file__).resolve().parents[1] / "resources" / "data" / "BlessingTree.json"
REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_DIR = (
    REPO_ROOT
    / "OverField"
    / "launcher_Data"
    / "StreamingAssets"
    / "yoo"
    / "DefaultPackage"
)
EVERGREEN_OPEN = "2020-01-01 00:00:00"
EVERGREEN_CLOSE = "2099-12-31 23:59:59"
COST_ITEM_ID = 125  # Wish Stone / 祈愿石


def schedules() -> Dict[int, dict]:
    return {
        r["i_d"]: r
        for r in res["BlessingTree"]["blessing_tree"]["datas"]
        if r.get("i_d")
    }


def infos() -> Dict[int, dict]:
    return {
        r["i_d"]: r
        for r in res["BlessingTree"]["blessing_tree_info"]["datas"]
        if r.get("i_d")
    }


def summarize() -> List[dict]:
    info_map = infos()
    rows = []
    for tid, meta in sorted(schedules().items()):
        info_id = meta.get("blessing_tree_info_i_d", tid)
        info = info_map.get(info_id, {})
        nodes = info.get("blessing_tree_info_group_info", ())
        rows.append(
            {
                "tree_id": tid,
                "info_id": info_id,
                "icon": meta.get("icon"),
                "shop_i_d": meta.get("shop_i_d"),
                "nodes": len(nodes),
                "opening_time": meta.get("opening_time"),
                "closing_time": meta.get("closing_time"),
                "orphan_info": info_id not in info_map,
            }
        )
    return rows


def orphan_infos() -> List[int]:
    used = {r.get("blessing_tree_info_i_d") for r in schedules().values()}
    return sorted(set(infos()) - used)


def apply_evergreen_inplace(data: dict) -> int:
    """Rewrite every blessing_tree window to evergreen. Returns rows touched."""
    changed = 0
    for row in data.get("blessing_tree", {}).get("datas", []):
        if not isinstance(row, dict):
            continue
        if row.get("opening_time") != EVERGREEN_OPEN or row.get("closing_time") != EVERGREEN_CLOSE:
            row["opening_time"] = EVERGREEN_OPEN
            row["closing_time"] = EVERGREEN_CLOSE
            changed += 1
    return changed


def apply_evergreen_to_res() -> int:
    """Patch the in-memory res table (after res_loader.init)."""
    block = res.get("BlessingTree")
    if not block:
        return 0
    # res stores tuples; rebuild mutable then freeze via convert is awkward —
    # mutate dict rows if still dicts, else rebuild section.
    raw = json.loads(json.dumps(block))  # tuples -> lists
    n = apply_evergreen_inplace(raw)
    from utils.res_loader import convert_lists_to_tuples

    res["BlessingTree"] = convert_lists_to_tuples(raw)
    return n


def _load_data_file() -> dict:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def _save_data_file(data: dict) -> None:
    DATA_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def persist_evergreen() -> int:
    data = _load_data_file()
    n = apply_evergreen_inplace(data)
    if n:
        _save_data_file(data)
    return n


def extract_tree(tree_id: int) -> dict:
    data = _load_data_file()
    sched = next(
        (r for r in data["blessing_tree"]["datas"] if r.get("i_d") == tree_id), None
    )
    if sched is None:
        raise KeyError(f"unknown wishing tree schedule {tree_id}")
    info_id = sched.get("blessing_tree_info_i_d", tree_id)
    info = next(
        (r for r in data["blessing_tree_info"]["datas"] if r.get("i_d") == info_id),
        None,
    )
    if info is None:
        raise KeyError(f"missing blessing_tree_info {info_id}")
    return {
        "tree_id": tree_id,
        "blessing_tree": copy.deepcopy(sched),
        "blessing_tree_info": copy.deepcopy(info),
    }


def replace_tree(
    tree_id: int, banner: dict, *, new_tree_id: Optional[int] = None
) -> int:
    """Upsert schedule + info. Returns the tree id written."""
    dest = new_tree_id or tree_id
    sched = banner.get("blessing_tree")
    info = banner.get("blessing_tree_info")
    if not sched or not info:
        raise ValueError("banner requires blessing_tree and blessing_tree_info")
    sched = copy.deepcopy(sched)
    info = copy.deepcopy(info)
    sched["i_d"] = dest
    info_id = dest
    sched["blessing_tree_info_i_d"] = info_id
    info["i_d"] = info_id
    sched.setdefault("opening_time", EVERGREEN_OPEN)
    sched.setdefault("closing_time", EVERGREEN_CLOSE)
    sched.setdefault("icon", dest)
    if "blessing_tree_info_group_info" not in info:
        raise ValueError("blessing_tree_info.blessing_tree_info_group_info required")

    data = _load_data_file()
    data["blessing_tree"]["datas"] = [
        r for r in data["blessing_tree"]["datas"] if r.get("i_d") != dest
    ] + [sched]
    data["blessing_tree"]["datas"].sort(key=lambda r: r.get("i_d", 0))
    data["blessing_tree_info"]["datas"] = [
        r for r in data["blessing_tree_info"]["datas"] if r.get("i_d") != info_id
    ] + [info]
    data["blessing_tree_info"]["datas"].sort(key=lambda r: r.get("i_d", 0))
    _save_data_file(data)
    return dest


def clone_tree(source_id: int, new_id: int) -> int:
    return replace_tree(source_id, extract_tree(source_id), new_tree_id=new_id)


def ensure_schedule_for_orphan_infos() -> List[int]:
    """Create evergreen blessing_tree rows for info templates that lack a schedule."""
    data = _load_data_file()
    have = {r["i_d"] for r in data["blessing_tree"]["datas"]}
    created = []
    for info in data["blessing_tree_info"]["datas"]:
        iid = info.get("i_d")
        if not iid or iid in have:
            continue
        data["blessing_tree"]["datas"].append(
            {
                "i_d": iid,
                "opening_time": EVERGREEN_OPEN,
                "closing_time": EVERGREEN_CLOSE,
                "blessing_tree_info_i_d": iid,
                "icon": iid,
                "shop_i_d": 400,
            }
        )
        created.append(iid)
    if created:
        data["blessing_tree"]["datas"].sort(key=lambda r: r.get("i_d", 0))
        apply_evergreen_inplace(data)
        _save_data_file(data)
    return created


def _find_blessing_tree_bundle() -> Path:
    man = next(BUNDLE_DIR.glob("PackageManifest_DefaultPackage_*.bytes"))
    blob = man.read_bytes()
    m = re.search(
        rb"BlessingTree\.bytes\x00\x00\x01\x00\x04\x00main(.{4})", blob, re.S
    )
    if not m:
        raise FileNotFoundError("BlessingTree.bytes not in PackageManifest")
    idx = struct.unpack("<I", m.group(1))[0]
    hashes = [h.group(1).decode() for h in re.finditer(rb"\x20\x00([0-9a-f]{32})", blob)]
    if idx >= len(hashes):
        raise RuntimeError(f"bundle index {idx} out of range")
    path = BUNDLE_DIR / f"{hashes[idx]}.bundle"
    if not path.exists():
        raise FileNotFoundError(path)
    return path


def _json_to_blessing_bytes(data: dict) -> bytes:
    """Serialize BlessingTree JSON to AllBlessingTreeDatas protobuf bytes."""
    import subprocess
    import tempfile
    from google.protobuf import (
        descriptor_pb2,
        descriptor_pool,
        json_format,
        message_factory,
    )

    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="of-bt-") as tmp:
        desc_path = Path(tmp) / "cfg.desc"
        subprocess.check_call(
            [
                "protoc",
                f"--descriptor_set_out={desc_path}",
                "--include_imports",
                "-I",
                str(root / "proto"),
                str(root / "proto" / "cfg.proto"),
            ]
        )
        fds = descriptor_pb2.FileDescriptorSet()
        fds.ParseFromString(desc_path.read_bytes())
        pool = descriptor_pool.DescriptorPool()
        for fd in fds.file:
            pool.Add(fd)
        desc = pool.FindMessageTypeByName("AllBlessingTreeDatas")
        cls = message_factory.GetMessageClass(desc)
        msg = cls()
        # json_format wants lists not tuples; ensure plain JSON types
        json_format.Parse(json.dumps(data), msg, ignore_unknown_fields=True)
        return msg.SerializeToString()


def sync_client_bundle(*, evergreen: bool = True) -> dict:
    """Push server BlessingTree.json into the client YooAsset TextAsset (Client scope)."""
    from utils.client_cfg_sync import sync_json_to_client

    data = _load_data_file()
    if evergreen:
        apply_evergreen_inplace(data)
        _save_data_file(data)
    stats = sync_json_to_client("BlessingTree", data)
    stats["trees"] = len(data["blessing_tree"]["datas"])
    stats["infos"] = len(data["blessing_tree_info"]["datas"])
    stats["evergreen"] = evergreen
    return stats
