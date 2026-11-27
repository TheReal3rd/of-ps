"""商店展示、商品池选择与限购周期统一读取当前资源配置。"""

import threading
import time

from config import Config
from proto.net_pb2 import Character, EBagItemTag, ItemDetail

import utils.db as db
from utils import refresh
from utils.res_loader import res

_purchase_locks = {}
_purchase_locks_meta = threading.Lock()
_PURCHASE_LOCKS_SOFT_MAX = 2048


def purchase_lock(player_id):
    """同一玩家的限购检查、扣款和发奖串行，避免免费礼包并发重复领取。"""
    with _purchase_locks_meta:
        lock = _purchase_locks.setdefault(player_id, threading.Lock())
        if len(_purchase_locks) > _PURCHASE_LOCKS_SOFT_MAX:
            _prune_idle_purchase_locks_locked()
        return lock


def _prune_idle_purchase_locks_locked():
    for pid, lock in list(_purchase_locks.items()):
        if lock.acquire(blocking=False):
            try:
                _purchase_locks.pop(pid, None)
            finally:
                lock.release()


def limit_key(grid):
    """展示与购买使用同一周期计数；每日沿用全服游戏日重置时间。"""
    refresh_type = grid.get("new_shop_refresh_type")
    if refresh_type == 2:
        period = f"d{refresh.day_index()}"
    elif refresh_type == 3:
        period = "w" + time.strftime("%G-W%V")
    elif refresh_type == 4:
        period = "m" + time.strftime("%Y%m")
    else:
        period = "p"
    return f"{grid['shop_pool_i_d']}:{period}"


def buy_times(player_id, grid):
    return int(db.get_kv(player_id, "shop_buy", limit_key(grid), 0) or 0)


def character_payment_shop_id(character_id):
    return int(character_id) + int(
        getattr(Config, "CHARACTER_ACHIEVE_PAYMENT_SHOP_OFFSET", 1_000_000)
    )


def character_id_for_payment_shop(shop_id):
    """Map Master-unlock shop id → character id, or 0 if not a payment shop."""
    offset = int(
        getattr(Config, "CHARACTER_ACHIEVE_PAYMENT_SHOP_OFFSET", 1_000_000)
    )
    char_id = int(shop_id) - offset
    if char_id <= 0:
        return 0
    for row in res.get("Character", {}).get("character", {}).get("datas") or ():
        if row.get("i_d") == char_id:
            return char_id
    return 0


def ensure_character_payment_unlocked(player_id, character_id):
    """Persist Character.is_unlock_payment; return (changed, Character|None)."""
    blobs = db.get_characters(player_id, character_id)
    if not blobs:
        return False, None
    chr = Character()
    chr.ParseFromString(blobs[0])
    if chr.is_unlock_payment:
        return False, chr
    chr.is_unlock_payment = True
    db.set_character(player_id, character_id, chr.SerializeToString())
    return True, chr


def character_payment_item_detail(character_id, chr):
    """PackNotice/Rsp ItemDetail carrying the unlocked Character blob."""
    detail = ItemDetail()
    detail.main_item.item_id = character_id
    detail.main_item.item_tag = EBagItemTag.EBagItemTag_Card
    detail.main_item.character.CopyFrom(chr)
    return detail


def mark_payment_shop_bought(player_id, shop_id):
    """Record permanent buy_times=1 for the character Master-unlock shop."""
    rows = grid_rows(shop_id) or ()
    if not rows:
        return
    grid = rows[0]
    key = limit_key(grid)
    if int(db.get_kv(player_id, "shop_buy", key, 0) or 0) < 1:
        db.set_kv(player_id, "shop_buy", key, 1)


def heal_character_payment_from_shop(player_id, shop_id):
    """If shop was paid (buy_times>=1) but flag missing, unlock. Returns Character or None."""
    char_id = character_id_for_payment_shop(shop_id)
    if not char_id:
        return None
    rows = grid_rows(shop_id) or ()
    if not rows:
        return None
    if buy_times(player_id, rows[0]) < 1:
        return None
    _, chr = ensure_character_payment_unlocked(player_id, char_id)
    return chr


def heal_character_payment(player_id, character_id):
    """Heal Master-track unlock from shop buy_times for a character id.

    Returns the Character blob (possibly unchanged) or None if the character
    is missing. Always safe to call from List / Award before reading
    ``is_unlock_payment``.
    """
    char_id = int(character_id or 0)
    if not char_id:
        return None
    shop_id = character_payment_shop_id(char_id)
    healed = heal_character_payment_from_shop(player_id, shop_id)
    if healed is not None:
        return healed
    blobs = db.get_characters(player_id, char_id)
    if not blobs:
        return None
    chr = Character()
    chr.ParseFromString(blobs[0])
    # Flag set but shop limit not recorded (UnlockPayment-only path): mirror.
    if chr.is_unlock_payment:
        mark_payment_shop_bought(player_id, shop_id)
    return chr


def sync_character_payment_notice(session, character_id, chr=None):
    """Push Card PackNotice so the client refreshes Master unlock / claims."""
    from network.msg_id import MsgId
    from proto.net_pb2 import PackNotice, StatusCode

    if session is None or not character_id:
        return
    if chr is None:
        chr = heal_character_payment(session.player_id, character_id)
    if chr is None:
        return
    detail = character_payment_item_detail(character_id, chr)
    notice = PackNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.items.add().CopyFrom(detail)
    session.send(MsgId.PackNotice, notice, 0)


_GRID_BY_ID = None


def _grid_by_id():
    global _GRID_BY_ID
    if _GRID_BY_ID is None:
        _GRID_BY_ID = {
            row["i_d"]: row
            for row in res.get("Shop", {}).get("grid", {}).get("datas") or ()
            if isinstance(row, dict) and "i_d" in row
        }
    return _GRID_BY_ID


def invalidate_shop_index() -> None:
    global _GRID_BY_ID
    _GRID_BY_ID = None


def grid_rows(shop_id):
    row = _grid_by_id().get(shop_id)
    if row is None:
        return None
    pools = {pool["i_d"]: pool for pool in res["Shop"]["pool"]["datas"]}
    result = []
    for source in row.get("items", ()):
        item = dict(source)
        # grid.index是展示排序，不是商品在pool.items中的index。
        pool_items = pools.get(source["shop_pool_i_d"], {}).get("items", ())
        item["pool_index"] = pool_items[0].get("index", 1) if pool_items else 1
        result.append(item)
    return result
