"""ROTA point shop (Shop id 1000 / currency 119) — canonical client catalog.

Official client Shop.bytes (residue .bundle.bak) exposes five offers priced in
ROTA点数 (item 119), not the stale May-2025 fashion dump that lived in
server Shop.json grid 1000:

  grid 1  → pool 1000 → 6020590 Demon Fox Outfit / 妖狐套装   (300000)
  grid 18 → pool 1017 → 6027010 Seraphim Set / 天使套装       (300000)
  grid 19 → pool 1018 → 1006010 Christmas Fishing Rod         (15000)
  grid 20 → pool 1019 → 1001006 Christmas Glove               (15000)
  grid 21 → pool 1021 → 5043902 Azure Moon (+badge 5176)      (180000)

Item 122 (ROTA积分) is the recharge-bonus flavour text; the shop tab and
pool prices both use currency 119. Align server grid 1000 to this catalog
and widen offer windows so the client does not hide dated slots.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from utils.res_loader import res

DATA_PATH = Path(__file__).resolve().parents[1] / "resources" / "data" / "Shop.json"
EVERGREEN_OPEN = "2020-01-01 00:00:00"
EVERGREEN_CLOSE = "2099-12-31 23:59:59"
ROTA_SHOP_ID = 1000
ROTA_CURRENCY_ID = 119  # ROTA点数 — shop prices + info.item_i_ds

# Residue client catalog (OverField .../DefaultPackage/*.bundle.bak).
CANONICAL_GRID_ITEMS: List[dict] = [
    {"grid_i_d": 1, "index": 100, "shop_pool_i_d": 1000, "buy_max_count": 1},
    {"grid_i_d": 18, "index": 1, "shop_pool_i_d": 1017, "buy_max_count": 1},
    {"grid_i_d": 19, "index": 100, "shop_pool_i_d": 1018, "buy_max_count": 1},
    {"grid_i_d": 20, "index": 101, "shop_pool_i_d": 1019, "buy_max_count": 1},
    {"grid_i_d": 21, "index": 102, "shop_pool_i_d": 1021, "buy_max_count": 1},
]

CANONICAL_POOLS: Dict[int, dict] = {
    1000: {
        "item_i_d": 6020590,
        "item_num": 1,
        "index": 1,
        "min_level": 1,
        "max_level": 100,
        "discount": 1.0,
        "show_discount": 1.0,
        "shop_currency_item": [{"currency_i_d": 119, "price": 300000}],
    },
    1017: {
        "item_i_d": 6027010,
        "item_num": 1,
        "index": 1,
        "min_level": 1,
        "max_level": 100,
        "discount": 1.0,
        "show_discount": 1.0,
        "shop_currency_item": [{"currency_i_d": 119, "price": 300000}],
    },
    1018: {
        "item_i_d": 1006010,
        "item_num": 1,
        "index": 1,
        "min_level": 1,
        "max_level": 100,
        "discount": 1.0,
        "show_discount": 1.0,
        "shop_currency_item": [{"currency_i_d": 119, "price": 15000}],
    },
    1019: {
        "item_i_d": 1001006,
        "item_num": 1,
        "index": 1,
        "min_level": 1,
        "max_level": 100,
        "discount": 1.0,
        "show_discount": 1.0,
        "shop_currency_item": [{"currency_i_d": 119, "price": 15000}],
    },
    1021: {
        "item_i_d": 5043902,
        "item_num": 1,
        "index": 1,
        "add_item_i_d": 5176,
        "add_item_num": 1,
        "min_level": 1,
        "max_level": 100,
        "discount": 1.0,
        "show_discount": 1.0,
        "shop_currency_item": [{"currency_i_d": 119, "price": 180000}],
    },
}


def _rota_pool_ids() -> Set[int]:
    return {int(it["shop_pool_i_d"]) for it in CANONICAL_GRID_ITEMS}


def _widen_item(item: dict) -> bool:
    changed = False
    if item.get("opening_time") != EVERGREEN_OPEN:
        item["opening_time"] = EVERGREEN_OPEN
        changed = True
    if item.get("closing_time") != EVERGREEN_CLOSE:
        item["closing_time"] = EVERGREEN_CLOSE
        changed = True
    return changed


def align_catalog_inplace(data: dict) -> int:
    """Force grid 1000 + ROTA pools to the residue client catalog. Returns touches."""
    changed = 0
    for row in data.get("info", {}).get("datas", []) or []:
        if not isinstance(row, dict) or row.get("i_d") != ROTA_SHOP_ID:
            continue
        if list(row.get("item_i_ds") or []) != [ROTA_CURRENCY_ID]:
            row["item_i_ds"] = [ROTA_CURRENCY_ID]
            changed += 1
        if row.get("opening_time") != EVERGREEN_OPEN:
            row["opening_time"] = EVERGREEN_OPEN
            changed += 1
        if row.get("closing_time") != EVERGREEN_CLOSE:
            row["closing_time"] = EVERGREEN_CLOSE
            changed += 1

    for row in data.get("grid", {}).get("datas", []) or []:
        if not isinstance(row, dict) or row.get("i_d") != ROTA_SHOP_ID:
            continue
        if row.get("items") != CANONICAL_GRID_ITEMS:
            row["items"] = [dict(x) for x in CANONICAL_GRID_ITEMS]
            changed += 1
        break

    pools = {
        p["i_d"]: p
        for p in data.get("pool", {}).get("datas", []) or []
        if isinstance(p, dict) and p.get("i_d") is not None
    }
    pool_list = data.setdefault("pool", {}).setdefault("datas", [])
    for pid, template in CANONICAL_POOLS.items():
        item = dict(template)
        _widen_item(item)
        if pid in pools:
            if pools[pid].get("items") != [item]:
                pools[pid]["items"] = [item]
                changed += 1
        else:
            pool_list.append({"i_d": pid, "items": [item]})
            changed += 1
    return changed


def apply_evergreen_inplace(data: dict) -> int:
    """Align catalog then ensure ROTA offer windows are evergreen."""
    changed = align_catalog_inplace(data)
    pool_ids = _rota_pool_ids()
    for pool in data.get("pool", {}).get("datas", []) or []:
        if not isinstance(pool, dict) or pool.get("i_d") not in pool_ids:
            continue
        for item in pool.get("items") or []:
            if isinstance(item, dict) and _widen_item(item):
                changed += 1
    return changed


def apply_evergreen_to_res() -> int:
    block = res.get("Shop")
    if not block:
        return 0
    raw = json.loads(json.dumps(block))
    n = apply_evergreen_inplace(raw)
    from utils.res_loader import convert_lists_to_tuples

    res["Shop"] = convert_lists_to_tuples(raw)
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
    _save_data_file(data)
    apply_evergreen_to_res()
    return n


def summarize() -> Dict[str, Any]:
    data = json.loads(json.dumps(res.get("Shop") or _load_data_file()))
    pools = {
        p["i_d"]: p
        for p in data.get("pool", {}).get("datas", [])
        if isinstance(p, dict)
    }
    grid = next(
        (
            g
            for g in data.get("grid", {}).get("datas", [])
            if isinstance(g, dict) and g.get("i_d") == ROTA_SHOP_ID
        ),
        {},
    )
    offers = []
    for slot in grid.get("items") or ():
        if not isinstance(slot, dict):
            continue
        pid = slot.get("shop_pool_i_d")
        item = ((pools.get(pid) or {}).get("items") or [{}])[0]
        offers.append(
            {
                "grid_i_d": slot.get("grid_i_d"),
                "pool_id": pid,
                "item_i_d": item.get("item_i_d"),
                "price": (item.get("shop_currency_item") or [{}])[0].get("price"),
                "currency_i_d": (item.get("shop_currency_item") or [{}])[0].get(
                    "currency_i_d"
                ),
                "opening_time": item.get("opening_time"),
                "closing_time": item.get("closing_time"),
            }
        )
    return {
        "shop_id": ROTA_SHOP_ID,
        "currency_id": ROTA_CURRENCY_ID,
        "offers": offers,
    }


def sync_client_rota_only(*, evergreen: bool = True) -> dict:
    """Patch only ROTA shop rows inside the client Shop.bytes (keep other shops)."""
    import tempfile
    import subprocess

    import UnityPy
    from google.protobuf import (
        descriptor_pb2,
        descriptor_pool,
        json_format,
        message_factory,
    )

    from utils.client_cfg_sync import (
        BUNDLE_DIR,
        find_textasset_bundle,
        json_to_cfg_bytes,
    )

    bundle_path = find_textasset_bundle("Shop")
    bak = bundle_path.with_suffix(bundle_path.suffix + ".bak")
    if not bak.exists():
        bak.write_bytes(bundle_path.read_bytes())

    env = UnityPy.load(str(bundle_path))
    asset = None
    raw = None
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        data = obj.read()
        name = getattr(data, "m_Name", None) or getattr(data, "name", None)
        if name != "Shop":
            continue
        asset = data
        script = data.m_Script
        raw = (
            script.encode("utf-8", "surrogateescape")
            if isinstance(script, str)
            else bytes(script)
        )
        break
    if asset is None or raw is None:
        raise RuntimeError("Shop TextAsset not found in client bundle")

    server_root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="of-rota-") as tmp:
        desc_path = Path(tmp) / "cfg.desc"
        subprocess.check_call(
            [
                "protoc",
                f"--descriptor_set_out={desc_path}",
                "--include_imports",
                "-I",
                str(server_root / "proto"),
                str(server_root / "proto" / "cfg.proto"),
            ]
        )
        fds = descriptor_pb2.FileDescriptorSet()
        fds.ParseFromString(desc_path.read_bytes())
        pool = descriptor_pool.DescriptorPool()
        for fd in fds.file:
            pool.Add(fd)
        cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("AllShopDatas"))
        msg = cls()
        msg.ParseFromString(raw)
        data = json_format.MessageToDict(msg, preserving_proto_field_name=True)

    touched = apply_evergreen_inplace(data) if evergreen else align_catalog_inplace(data)
    payload = json_to_cfg_bytes("Shop", data)
    asset.m_Script = payload.decode("utf-8", "surrogateescape")
    asset.save()
    with open(bundle_path, "wb") as f:
        f.write(env.file.save())
    return {
        "stem": "Shop",
        "bundle": str(bundle_path),
        "backup": str(bak),
        "bytes": len(payload),
        "touched": touched,
        "offers": summarize()["offers"],
        "scope": "client-rota-only",
    }


def sync_client_bundle(*, evergreen: bool = True) -> dict:
    """Prefer surgical ROTA patch so other client shop tabs stay intact."""
    return sync_client_rota_only(evergreen=evergreen)
