"""Gacha pool resolution, including synthetic special banners.

Special / event banner IDs that are missing from Gacha.json (client CDN can be
ahead of of-ps dumps) are synthesized so pulls still work. Legendary (quality 4)
characters are included at a very low rate for balance.
"""
from __future__ import annotations

import datetime
import random
from functools import lru_cache
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from config import Config
from utils.res_loader import res

# Weight units for synthetic special-banner draws.
_WEIGHT_COMMON = 700
_WEIGHT_RARE = 220
_WEIGHT_EPIC_CHAR = 70


@lru_cache(maxsize=1)
def _legendary_character_ids() -> Tuple[int, ...]:
    """Top-rarity playable characters (Item.quality >= 4)."""
    qualities = {
        row["i_d"]: int(row.get("quality") or 0)
        for row in res["Item"]["item"]["datas"]
        if isinstance(row, dict) and row.get("i_d")
    }
    out = []
    for row in res["Character"]["character"]["datas"]:
        if not isinstance(row, dict):
            continue
        cid = row.get("i_d")
        if not cid:
            continue
        if qualities.get(cid, 0) >= 4:
            out.append(int(cid))
    return tuple(out)


@lru_cache(maxsize=1)
def _reward_pool_items(pool_id: int) -> Tuple[int, ...]:
    for row in res["Gacha"]["reward_pool"]["datas"]:
        if row.get("i_d") == pool_id:
            return tuple(
                int(it["item_i_d"])
                for it in (row.get("items") or ())
                if isinstance(it, dict) and it.get("item_i_d")
            )
    return ()


def _info_row(gacha_id: int) -> Optional[dict]:
    for row in res["Gacha"]["info"]["datas"]:
        if row.get("i_d") == gacha_id:
            return row
    return None


def _pool_row(gacha_id: int) -> Optional[dict]:
    for row in res["Gacha"]["pool"]["datas"]:
        if row.get("i_d") == gacha_id:
            return row
    return None


def is_special_banner(gacha_id: int) -> bool:
    specials = getattr(Config, "GACHA_SPECIAL_BANNER_IDS", ()) or ()
    if gacha_id in specials:
        return True
    # Unknown to dump but requested by client → treat as special.
    return _info_row(gacha_id) is None or _pool_row(gacha_id) is None


def _template_info_for_special() -> dict:
    """Prefer limited-ticket special banners (110) over permanent starstone pools."""
    for gid in (3016, 3019, 103005, 2000, 1000):
        row = _info_row(gid)
        if row:
            return row
    return {}


def resolve_info(gacha_id: int) -> dict:
    """Return gacha info dict (real or synthetic)."""
    row = _info_row(gacha_id)
    if row and _pool_row(gacha_id) is not None:
        return row
    # Info exists but pool missing (e.g. 103005) — keep costs, mark synthetic pity.
    if row:
        out = dict(row)
        if not out.get("max_times"):
            out["max_times"] = int(
                getattr(Config, "GACHA_SPECIAL_LEGENDARY_PITY", 90)
            )
        if not out.get("big_guarantee_pool_i_d"):
            out["big_guarantee_pool_i_d"] = -1  # synthetic pity flag
        return out

    base = _template_info_for_special()
    return {
        "i_d": gacha_id,
        "consume_item1_i_d": base.get("consume_item1_i_d")
        or base.get("consume_item2_i_d")
        or 110,
        "method1_count": base.get("method1_count", 1) or 1,
        "consume_item1_num": base.get("consume_item1_num", 1) or 1,
        "consume_item2_i_d": base.get("consume_item2_i_d") or 110,
        "consume_item2_num": base.get("consume_item2_num") or 10,
        "big_guarantee_pool_i_d": -1,
        "max_times": int(getattr(Config, "GACHA_SPECIAL_LEGENDARY_PITY", 90)),
    }


def _configured_rewards(gacha_id: int) -> Tuple[List[int], List[int], int]:
    """Standard dump-backed rewards / guarantee pool / gt_pool id."""
    pool = _pool_row(gacha_id)
    info = _info_row(gacha_id) or {}
    if not pool:
        return [], [], 0
    pool_ids = [
        it["free_gacha_pool_i_d"]
        for it in (pool.get("items") or ())
        if isinstance(it, dict) and it.get("free_gacha_pool_i_d")
    ]
    rewards: List[int] = []
    rewards_gt: List[int] = []
    gt_pool = int(info.get("big_guarantee_pool_i_d") or 0)
    for pid in pool_ids:
        rewards.extend(_reward_pool_items(pid))
    if gt_pool > 0:
        rewards_gt.extend(_reward_pool_items(gt_pool))
    return rewards, rewards_gt, gt_pool


def _weighted_pick(entries: Sequence[Tuple[int, int]]) -> int:
    """entries: (item_id, weight)."""
    total = sum(w for _, w in entries)
    if total <= 0:
        raise ValueError("empty gacha weight table")
    roll = random.uniform(0, total)
    acc = 0.0
    for item_id, weight in entries:
        acc += weight
        if roll <= acc:
            return item_id
    return entries[-1][0]


def build_special_weight_table() -> List[Tuple[int, int]]:
    """Low legendary rate + normal filler from permanent pools 100/200/300."""
    table: List[Tuple[int, int]] = []
    for iid in _reward_pool_items(100):
        table.append((iid, _WEIGHT_COMMON))
    for iid in _reward_pool_items(200):
        table.append((iid, _WEIGHT_RARE))
    for iid in _reward_pool_items(300):
        table.append((iid, _WEIGHT_EPIC_CHAR))
    legs = _legendary_character_ids()
    per = max(1, int(getattr(Config, "GACHA_SPECIAL_LEGENDARY_WEIGHT", 3) or 3))
    for cid in legs:
        table.append((cid, per))
    return table


@lru_cache(maxsize=1)
def _special_table() -> Tuple[Tuple[int, int], ...]:
    return tuple(build_special_weight_table())


def draw_one(
    gacha_id: int,
    *,
    guarantee_count: int,
    is_single: bool,
    force_item: Optional[int] = None,
) -> Tuple[int, int, int]:
    """
    Returns (item_id, new_guarantee_count, guarantee_remaining_display).

    guarantee_count is pulls since last legendary (or big guarantee).
    """
    info = resolve_info(gacha_id)
    pity_cap = int(info.get("max_times") or 90)
    special = is_special_banner(gacha_id)

    if force_item:
        return force_item, 0, pity_cap

    if not special:
        rewards, rewards_gt, gt_pool = _configured_rewards(gacha_id)
        if not rewards:
            special = True
        else:
            gt = guarantee_count
            if rewards_gt and gt + 1 >= pity_cap:
                item = random.choice(rewards_gt)
                return item, 0, pity_cap
            item = random.choice(rewards)
            legs = set(_legendary_character_ids())
            if item in legs:
                return item, 0, pity_cap
            gt += 1
            remain = max(0, pity_cap - gt) if gt_pool else 0
            return item, gt, remain

    # Synthetic special banner — any legendary at very low weight + soft pity.
    table = list(_special_table())
    legs = set(_legendary_character_ids())
    gt = guarantee_count
    if legs and gt + 1 >= pity_cap:
        item = random.choice(tuple(legs))
        return item, 0, pity_cap
    item = _weighted_pick(table)
    if item in legs:
        return item, 0, pity_cap
    gt += 1
    return item, gt, max(0, pity_cap - gt)


def _rotating_candidates() -> Tuple[int, ...]:
    """Limited gacha balls (type 3) that have a real pool to pull from."""
    found: List[int] = []
    for row in res.get("Gacha", {}).get("info", {}).get("datas", ()):
        if not isinstance(row, dict):
            continue
        if int(row.get("new_u_i_gacha_type") or 0) != 3:
            continue
        if not row.get("opening_time"):
            continue
        gid = int(row.get("i_d") or 0)
        if gid <= 0 or _pool_row(gid) is None:
            continue
        found.append(gid)
    return tuple(sorted(set(found)))


def pick_monthly_banners(
    candidates: Sequence[int], year: int, month: int
) -> Tuple[int, ...]:
    """Two different banners for this month, avoiding last month's pair when possible."""
    cands = tuple(dict.fromkeys(int(x) for x in candidates))
    if len(cands) <= 2:
        return cands

    def pair_for(seed: int, avoid: Iterable[int]) -> Tuple[int, int]:
        order = list(cands)
        random.Random(seed).shuffle(order)
        blocked = {int(x) for x in avoid}
        chosen: List[int] = [gid for gid in order if gid not in blocked]
        if len(chosen) < 2:
            for gid in order:
                if gid not in chosen:
                    chosen.append(gid)
                if len(chosen) >= 2:
                    break
        return chosen[0], chosen[1]

    seed = year * 12 + month
    prev_month = 12 if month == 1 else month - 1
    prev_year = year - 1 if month == 1 else year
    previous = pair_for(prev_year * 12 + prev_month, ())
    return pair_for(seed, previous)


def banner_rotation_enabled() -> bool:
    try:
        from utils import server_options

        return bool((server_options.load().get("gacha") or {}).get("rotate_banners"))
    except Exception:
        return False


def monthly_banner_ids(when: Optional[datetime.datetime] = None) -> Tuple[int, ...]:
    when = when or datetime.datetime.now()
    return pick_monthly_banners(_rotating_candidates(), when.year, when.month)


def list_visible_gacha_ids() -> List[int]:
    ids = list(getattr(Config, "GACHA_VISIBLE_IDS", ()) or ())
    if banner_rotation_enabled():
        rotating = set(_rotating_candidates())
        kept = [gid for gid in ids if gid not in rotating]
        for gid in monthly_banner_ids():
            if gid not in kept:
                kept.append(gid)
        return kept
    for extra in getattr(Config, "GACHA_SPECIAL_BANNER_IDS", ()) or ():
        if extra not in ids:
            ids.append(extra)
    return ids


def legendary_rate_estimate() -> Dict[str, float]:
    """Debug helper: approximate per-pull legendary chance on special banners."""
    table = build_special_weight_table()
    legs = set(_legendary_character_ids())
    total = sum(w for _, w in table)
    leg_w = sum(w for i, w in table if i in legs)
    return {
        "legendaries": float(len(legs)),
        "total_weight": float(total),
        "legendary_weight": float(leg_w),
        "rate": (leg_w / total) if total else 0.0,
    }
