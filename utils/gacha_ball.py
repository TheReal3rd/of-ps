"""Gashapon / gacha-ball (ActivityTurntable) discovery, offers, extract & replace.

Banners live in resources/data/ActivityTurntable.json:
  - activity_turntable: machine meta (cost, show fashions, pool id)
  - turntable_pool: weighted limited stock slots
  - turntable_reward: optional draw-count milestones (only 7001 in dump)

Private-server offering is driven by Config.TURNTABLE_EVERGREEN_ALL — one
evergreen instance per template, using the canonical Activity.json id when
known (else the template id itself).
"""

from __future__ import annotations

import copy
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.res_loader import res

DATA_PATH = Path(__file__).resolve().parents[1] / "resources" / "data" / "ActivityTurntable.json"
COST_ITEM_ID = 126  # Gacha Coin / 扭蛋币


def _ms(opening: Optional[str]) -> int:
    if not opening:
        return 0
    return int(datetime.strptime(opening, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)


def templates() -> Dict[int, dict]:
    return {
        r["i_d"]: r
        for r in res["ActivityTurntable"]["activity_turntable"]["datas"]
        if r.get("i_d")
    }


def pools() -> Dict[int, dict]:
    return {
        r["i_d"]: r
        for r in res["ActivityTurntable"]["turntable_pool"]["datas"]
        if r.get("i_d")
    }


def rewards() -> Dict[int, dict]:
    section = res["ActivityTurntable"].get("turntable_reward") or {}
    return {r["i_d"]: r for r in section.get("datas", ()) if r.get("i_d")}


def title_of(template_id: int, lang: str = "String_English") -> str:
    section = res.get(lang, {}).get("string_activity_turntable", {})
    for row in section.get("datas", ()):
        if row.get("i_d") == template_id:
            text = row.get("text")
            if isinstance(text, (list, tuple)) and text and text[0]:
                return str(text[0])
            break
    return f"Gashapon {template_id}"


def canonical_activity_id(template_id: int) -> Tuple[int, int]:
    """Return (activity_id, start_ms) for a template.

    Prefers Activity row where i_d == template_id; else the latest remount.
    """
    exact = None
    latest = None
    for row in res["Activity"]["activity"]["datas"]:
        if row.get("new_activity_type") != 6:
            continue
        tmpl = row.get("activity_i_d", row["i_d"])
        if tmpl != template_id:
            continue
        start = _ms(row.get("opening_time"))
        cand = (row["i_d"], start)
        if row["i_d"] == template_id:
            exact = cand
        if latest is None or start >= latest[1]:
            latest = cand
    if exact:
        return exact
    if latest:
        return latest
    return (template_id, 0)


def evergreen_offers() -> Dict[int, Tuple[int, int, int, int]]:
    """activity_id -> (kind=6, template_id, start_ms, end_ms=0). One per template."""
    out: Dict[int, Tuple[int, int, int, int]] = {}
    seen_tmpl = set()
    for tmpl in sorted(templates()):
        aid, start = canonical_activity_id(tmpl)
        # Keep a single offer per template; prefer earlier insertion order (sorted tmpl).
        if tmpl in seen_tmpl:
            continue
        # If another template already claimed this activity id, fall back to tmpl id.
        if aid in out and out[aid][1] != tmpl:
            aid = tmpl
            start = 0
        out[aid] = (6, tmpl, start or int(time.time() * 1000) - 86400000, 0)
        seen_tmpl.add(tmpl)
    return out


def summarize() -> List[dict]:
    rows = []
    offer_by_tmpl = {v[1]: k for k, v in evergreen_offers().items()}
    for tmpl, meta in sorted(templates().items()):
        pool_id = meta.get("turntable_pool_i_d")
        pool = pools().get(pool_id, {})
        items = pool.get("turntable_pool_item", ())
        rows.append(
            {
                "template_id": tmpl,
                "activity_id": offer_by_tmpl.get(tmpl),
                "title": title_of(tmpl),
                "pool_id": pool_id,
                "slots": len(items),
                "special": sum(1 for i in items if i.get("is_special")),
                "stock": sum(i.get("limit_num", 0) for i in items),
                "has_milestone_reward": tmpl in rewards(),
                "cost_item": meta.get("cost_item_i_d", COST_ITEM_ID),
            }
        )
    return rows


def extract_banner(template_id: int) -> dict:
    """Snapshot one machine (meta + pool + optional milestone reward) for editing."""
    meta = templates().get(template_id)
    if meta is None:
        raise KeyError(f"unknown turntable template {template_id}")
    pool_id = meta.get("turntable_pool_i_d")
    pool = pools().get(pool_id)
    if pool is None:
        raise KeyError(f"missing pool {pool_id} for template {template_id}")
    payload = {
        "template_id": template_id,
        "title": title_of(template_id),
        "activity_turntable": copy.deepcopy(dict(meta)),
        "turntable_pool": copy.deepcopy(dict(pool)),
        "turntable_reward": copy.deepcopy(dict(rewards()[template_id]))
        if template_id in rewards()
        else None,
    }
    # tuples -> lists for JSON
    return json.loads(json.dumps(payload))


def _load_data_file() -> dict:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def _save_data_file(data: dict) -> None:
    DATA_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def replace_banner(template_id: int, banner: dict, *, new_template_id: Optional[int] = None) -> int:
    """Replace (or clone into new_template_id) a machine definition on disk.

    `banner` may be the extract_banner() shape or a raw dict with
    activity_turntable / turntable_pool [/ turntable_reward].

    Returns the template id written.
    """
    dest = new_template_id or template_id
    meta = banner.get("activity_turntable") or banner.get("meta")
    pool = banner.get("turntable_pool") or banner.get("pool")
    if not meta or not pool:
        raise ValueError("banner requires activity_turntable and turntable_pool")

    meta = copy.deepcopy(meta)
    pool = copy.deepcopy(pool)
    reward = banner.get("turntable_reward")

    pool_id = dest * 10 + 1
    meta["i_d"] = dest
    meta["turntable_pool_i_d"] = pool_id
    meta.setdefault("cost_item_i_d", COST_ITEM_ID)
    meta.setdefault("one_need_item_num", 1)
    meta.setdefault("first_one_need_item_num", 6)
    meta.setdefault("text_i_d", dest)
    meta.setdefault("new_turntable_type", 1)
    pool["i_d"] = pool_id
    if "turntable_pool_item" not in pool:
        raise ValueError("turntable_pool.turntable_pool_item required")

    data = _load_data_file()
    # upsert meta
    t_datas = list(data.setdefault("activity_turntable", {}).setdefault("datas", []))
    t_datas = [r for r in t_datas if r.get("i_d") != dest]
    t_datas.append(meta)
    t_datas.sort(key=lambda r: r.get("i_d", 0))
    data["activity_turntable"]["datas"] = t_datas

    p_datas = list(data.setdefault("turntable_pool", {}).setdefault("datas", []))
    p_datas = [r for r in p_datas if r.get("i_d") != pool_id]
    p_datas.append(pool)
    p_datas.sort(key=lambda r: r.get("i_d", 0))
    data["turntable_pool"]["datas"] = p_datas

    if reward:
        reward = copy.deepcopy(reward)
        reward["i_d"] = dest
        r_datas = list(data.setdefault("turntable_reward", {}).setdefault("datas", []))
        r_datas = [r for r in r_datas if r.get("i_d") != dest]
        r_datas.append(reward)
        r_datas.sort(key=lambda r: r.get("i_d", 0))
        data["turntable_reward"]["datas"] = r_datas

    _save_data_file(data)
    return dest


def clone_banner(
    source_template_id: int,
    new_template_id: int,
    *,
    title: Optional[str] = None,
    pool_items: Optional[List[dict]] = None,
) -> int:
    """Clone an existing machine to a new template id, optionally swapping pool rows."""
    banner = extract_banner(source_template_id)
    if pool_items is not None:
        banner["turntable_pool"]["turntable_pool_item"] = pool_items
    if title:
        banner["title"] = title
    return replace_banner(source_template_id, banner, new_template_id=new_template_id)


def sync_client_bundle() -> dict:
    """Push ActivityTurntable.json into the client YooAsset TextAsset (Client scope)."""
    from utils.client_cfg_sync import sync_json_to_client

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    stats = sync_json_to_client("ActivityTurntable", data)
    stats["templates"] = len(data.get("activity_turntable", {}).get("datas", []))
    stats["pools"] = len(data.get("turntable_pool", {}).get("datas", []))
    return stats
