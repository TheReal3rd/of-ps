"""Seasonal / restaurant minigame schedule (SeasonalMiniGames + Activity).

TODO(minigame): Feature disabled (Config.MINIGAME_EVERGREEN_ALL = False).
Café / Hot Pot / Christmas House / Reunion Dinner never fully worked in the
client Game Select / food drag-drop flow. Keep helpers here; re-enable after
SeasonalMiniGames + Activity + RestaurantGame dungeon rows sync correctly.

The client minigame menu filters by SeasonalMiniGames.bytes windows.
Server gameplay needs matching Activity rows in ACTIVITY_VISIBLE_IDS.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Tuple

from utils.res_loader import res

DATA_DIR = Path(__file__).resolve().parents[1] / "resources" / "data"
SEASONAL_PATH = DATA_DIR / "SeasonalMiniGames.json"
ACTIVITY_PATH = DATA_DIR / "Activity.json"

EVERGREEN_OPEN = "2020-01-01 00:00:00"
EVERGREEN_CLOSE = "2099-12-31 23:59:59"

# Café / Hot Pot / Christmas House / Reunion Dinner
MINIGAME_ACTIVITY_IDS: Tuple[int, ...] = (12000, 12001, 12002, 12003)
ACTIVITY_TYPE_RESTAURANT = 5


def seasonal_ids() -> List[int]:
    rows = (
        res.get("SeasonalMiniGames", {})
        .get("mini_games_activity", {})
        .get("datas")
        or ()
    )
    out = [int(r["i_d"]) for r in rows if isinstance(r, dict) and r.get("i_d")]
    return out or list(MINIGAME_ACTIVITY_IDS)


def apply_evergreen_seasonal_inplace(data: dict) -> int:
    changed = 0
    for row in data.get("mini_games_activity", {}).get("datas") or []:
        if not isinstance(row, dict):
            continue
        if (
            row.get("start_time") != EVERGREEN_OPEN
            or row.get("end_time") != EVERGREEN_CLOSE
        ):
            row["start_time"] = EVERGREEN_OPEN
            row["end_time"] = EVERGREEN_CLOSE
            changed += 1
    return changed


def apply_evergreen_activity_inplace(data: dict) -> int:
    """Ensure Activity rows for minigame ids exist and are evergreen."""
    block = data.setdefault("activity", {}).setdefault("datas", [])
    by_id = {r["i_d"]: r for r in block if isinstance(r, dict) and "i_d" in r}
    changed = 0
    for aid in MINIGAME_ACTIVITY_IDS:
        row = by_id.get(aid)
        if row is None:
            row = {
                "i_d": aid,
                "opening_time": EVERGREEN_OPEN,
                "closing_time": EVERGREEN_CLOSE,
                "text_i_d": aid,
                "icon_i_d": aid,
                "index": 600,
                "new_activity_type": ACTIVITY_TYPE_RESTAURANT,
                # Parsed by ActivityOperatingData as NpcID (Zoe / cafe).
                "photo_url": "10002",
            }
            block.append(row)
            by_id[aid] = row
            changed += 1
            continue
        dirty = False
        if row.get("opening_time") != EVERGREEN_OPEN:
            row["opening_time"] = EVERGREEN_OPEN
            dirty = True
        if row.get("closing_time") != EVERGREEN_CLOSE:
            row["closing_time"] = EVERGREEN_CLOSE
            dirty = True
        if row.get("new_activity_type") != ACTIVITY_TYPE_RESTAURANT:
            row["new_activity_type"] = ACTIVITY_TYPE_RESTAURANT
            dirty = True
        if row.get("photo_url") != "10002":
            row["photo_url"] = "10002"
            dirty = True
        if dirty:
            changed += 1
    return changed


def apply_evergreen_to_res() -> Dict[str, int]:
    from utils.res_loader import convert_lists_to_tuples

    stats = {"seasonal": 0, "activity": 0}
    seasonal = res.get("SeasonalMiniGames")
    if seasonal:
        raw = json.loads(json.dumps(seasonal))
        stats["seasonal"] = apply_evergreen_seasonal_inplace(raw)
        res["SeasonalMiniGames"] = convert_lists_to_tuples(raw)
    activity = res.get("Activity")
    if activity:
        raw = json.loads(json.dumps(activity))
        stats["activity"] = apply_evergreen_activity_inplace(raw)
        res["Activity"] = convert_lists_to_tuples(raw)
    return stats


def persist_evergreen() -> Dict[str, int]:
    seasonal = json.loads(SEASONAL_PATH.read_text(encoding="utf-8"))
    n_s = apply_evergreen_seasonal_inplace(seasonal)
    SEASONAL_PATH.write_text(
        json.dumps(seasonal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    activity = json.loads(ACTIVITY_PATH.read_text(encoding="utf-8"))
    n_a = apply_evergreen_activity_inplace(activity)
    ACTIVITY_PATH.write_text(
        json.dumps(activity, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {"seasonal": n_s, "activity": n_a}


def sync_client_bundle(*, evergreen: bool = True) -> dict:
    """Push SeasonalMiniGames + Activity + RestaurantGame into client TextAssets.

    GameSelect lists seasons from SeasonalMiniGames, then opens Café/Hot Pot
    etc. using RestaurantGame rows filtered by activity_i_d. Missing dungeon
    rows for a season make that entry look empty / "in preparation".
    """
    from utils.client_cfg_sync import sync_json_to_client

    seasonal = json.loads(SEASONAL_PATH.read_text(encoding="utf-8"))
    activity = json.loads(ACTIVITY_PATH.read_text(encoding="utf-8"))
    restaurant = json.loads(
        (DATA_DIR / "RestaurantGame.json").read_text(encoding="utf-8")
    )
    if evergreen:
        apply_evergreen_seasonal_inplace(seasonal)
        apply_evergreen_activity_inplace(activity)
    # photo_url/pc_url are parsed as NpcID/NpcShopID for Operating activities.
    for row in activity.get("activity", {}).get("datas") or []:
        if not isinstance(row, dict):
            continue
        if row.get("i_d") not in MINIGAME_ACTIVITY_IDS:
            continue
        # Zoe (cafe maid) NPC 10002 owns ENPCFunction_Coffee.
        row.setdefault("photo_url", "10002")
        if not row.get("photo_url"):
            row["photo_url"] = "10002"
    stats_s = sync_json_to_client("SeasonalMiniGames", seasonal)
    stats_a = sync_json_to_client("Activity", activity)
    stats_r = sync_json_to_client("RestaurantGame", restaurant)
    return {
        "evergreen": evergreen,
        "SeasonalMiniGames": stats_s,
        "Activity": stats_a,
        "RestaurantGame": stats_r,
    }


def send_open_notice(session, activity_ids=None) -> list:
    """Tell the client these operating/minigame activities are open.

    No-op while Config.MINIGAME_EVERGREEN_ALL is False (TODO(minigame)).
    """
    from config import Config
    from network.msg_id import MsgId
    from proto import net_pb2 as pb

    if not getattr(Config, "MINIGAME_EVERGREEN_ALL", False):
        return []
    ids = list(activity_ids) if activity_ids is not None else list(seasonal_ids())
    if not ids:
        return []
    notice = pb.ActivityChangeNotice()
    notice.status = pb.StatusCode.StatusCode_OK
    notice.is_open = True
    notice.activity_id.extend(int(i) for i in ids)
    session.send(MsgId.ActivityChangeNotice, notice, 0)
    return ids


def send_close_notice(session, activity_ids=None) -> list:
    """Force-close minigame activities on the client (undoes minigame open)."""
    from network.msg_id import MsgId
    from proto import net_pb2 as pb

    ids = list(activity_ids) if activity_ids is not None else list(
        MINIGAME_ACTIVITY_IDS
    ) + list(seasonal_ids())
    # Dedupe while preserving order.
    seen = set()
    ordered = []
    for aid in ids:
        aid = int(aid)
        if aid in seen:
            continue
        seen.add(aid)
        ordered.append(aid)
    if not ordered:
        return []
    notice = pb.ActivityChangeNotice()
    notice.status = pb.StatusCode.StatusCode_OK
    notice.is_open = False
    notice.activity_id.extend(ordered)
    session.send(MsgId.ActivityChangeNotice, notice, 0)
    return ordered


def repair_player_minigame_state(session) -> dict:
    """Undo minigame-command fallout for one online player.

    Removes GAME_HALL unlock and tells the client those activities are closed.
    """
    from config import Config
    import utils.db as db

    player_id = session.player_id
    hall = int(getattr(Config, "GAME_HALL_UNLOCK_FUNCTION_ID", 100000043) or 0)
    removed = db.remove_unlock_functions(player_id, (hall,)) if hall else []
    if hall:
        try:
            db.del_kv(player_id, "unlock_tip", hall)
        except Exception:
            pass
    closed = send_close_notice(session)
    return {
        "player_id": player_id,
        "removed_unlocks": removed,
        "closed_activities": closed,
    }


def evergreen_activity_entries() -> Dict[int, tuple]:
    """aid -> (kind, template, start_ms, end_ms) for activity_state injection."""
    import time
    from datetime import datetime

    start = int(
        datetime.strptime(EVERGREEN_OPEN, "%Y-%m-%d %H:%M:%S").timestamp() * 1000
    )
    end = int(
        datetime.strptime(EVERGREEN_CLOSE, "%Y-%m-%d %H:%M:%S").timestamp() * 1000
    )
    # Keep end in the future relative to now even if clock skews oddly.
    end = max(end, int(time.time() * 1000) + 86400_000)
    out = {}
    for aid in seasonal_ids():
        out[aid] = (ACTIVITY_TYPE_RESTAURANT, aid, start, end)
    return out
