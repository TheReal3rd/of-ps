"""Track feature-unlock tip confirmations so login does not re-spam panels."""

import utils.db as db
from utils.res_loader import res

SHOWN_VALUE = "已显示"

_ALL_UNLOCK_IDS = None
_TIP_UNLOCK_IDS = None
_TIP_TITLE_TO_ID = None
_TIP_ID_TO_TITLES = None


def _all_unlock_ids():
    global _ALL_UNLOCK_IDS
    if _ALL_UNLOCK_IDS is None:
        rows = res.get("PlayerUnlock", {}).get("player_unlock", {}).get("datas") or ()
        _ALL_UNLOCK_IDS = {
            int(row["i_d"])
            for row in rows
            if isinstance(row, dict) and row.get("i_d")
        }
    return _ALL_UNLOCK_IDS


def _tip_unlock_ids():
    """Unlocks that show a tip panel (is_show_tips) plus any with tip strings.

    Official data only flags some rows with is_show_tips, but the client also
    surfaces tip text for ability unlocks like parachute (101000001) that omit
    the flag. Include every PlayerUnlock id that has a string title.
    """
    global _TIP_UNLOCK_IDS
    if _TIP_UNLOCK_IDS is None:
        rows = res.get("PlayerUnlock", {}).get("player_unlock", {}).get("datas") or ()
        flagged = {
            int(row["i_d"])
            for row in rows
            if isinstance(row, dict) and row.get("i_d") and row.get("is_show_tips")
        }
        titled = set(_tip_title_map().values())
        _TIP_UNLOCK_IDS = flagged | titled | {
            uid for uid in _all_unlock_ids() if 101000000 <= uid <= 101999999
        }
    return _TIP_UNLOCK_IDS


def _tip_id_titles():
    """unlock id → set of title strings across languages."""
    global _TIP_ID_TO_TITLES
    if _TIP_ID_TO_TITLES is not None:
        return _TIP_ID_TO_TITLES
    titles = {}
    unlock_ids = _all_unlock_ids()
    for lang_key in (
        "String_Simplified",
        "String_English",
        "String_Traditional",
        "String_Japanese",
        "String_Korea",
    ):
        block = res.get(lang_key, {}).get("string_item_text", {})
        for row in block.get("datas") or ():
            if not isinstance(row, dict):
                continue
            uid = row.get("i_d")
            if uid not in unlock_ids:
                continue
            text = row.get("text") or ()
            if isinstance(text, (list, tuple)) and text:
                title = str(text[0]).strip()
                if title:
                    titles.setdefault(int(uid), set()).add(title)
    _TIP_ID_TO_TITLES = titles
    return _TIP_ID_TO_TITLES


def _tip_title_map():
    """Map unlock tip title text → unlock function id (from String tables)."""
    global _TIP_TITLE_TO_ID
    if _TIP_TITLE_TO_ID is not None:
        return _TIP_TITLE_TO_ID
    titles = {}
    for uid, names in _tip_id_titles().items():
        for title in names:
            titles[title] = uid
    _TIP_TITLE_TO_ID = titles
    return _TIP_TITLE_TO_ID


def _resolve_unlock_id(key):
    if not key:
        return None
    raw = str(key).strip()
    if raw.isdigit():
        uid = int(raw)
        if uid in _all_unlock_ids():
            return uid
    return _tip_title_map().get(raw)


def mark_confirmed(player_id, key, value=None):
    """Record tip confirmation from SetArchiveInfo (or equivalent)."""
    uid = _resolve_unlock_id(key)
    if uid is None:
        # Guide-image keys still count as confirmed archive rows; nothing else.
        return
    db.set_kv(player_id, "unlock_tip", str(uid), 1)


def mark_confirmed_ids(player_id, function_ids, *, existing_tips=None, existing_archive=None):
    """Mark tip unlocks as seen (after Notice send or login seed).

    Pass preloaded ``existing_tips`` / ``existing_archive`` maps to avoid
    hundreds of per-key reads on login.
    """
    tip_ids = _tip_unlock_ids()
    tips = existing_tips if existing_tips is not None else db.get_kv_ns(player_id, "unlock_tip")
    archive = (
        existing_archive
        if existing_archive is not None
        else db.get_kv_ns(player_id, "archive")
    )
    for fid in function_ids:
        if fid not in tip_ids:
            continue
        key = str(fid)
        if key not in tips:
            db.set_kv(player_id, "unlock_tip", key, 1)
            tips[key] = 1
        for title in _tip_id_titles().get(int(fid), ()):
            if title not in archive:
                db.set_kv(player_id, "archive", title, SHOWN_VALUE)
                archive[title] = SHOWN_VALUE


def is_confirmed(player_id, unlock_id):
    return bool(db.get_kv(player_id, "unlock_tip", str(unlock_id)))


def should_suppress_tip(player_id, key):
    """True when GetArchiveInfo should return 已显示 for this unlock tip key."""
    uid = _resolve_unlock_id(key)
    if uid is None:
        return False
    if is_confirmed(player_id, uid):
        return True
    # Owned tip unlocks: after the Notice was shown once, suppress login spam.
    if db.has_unlock_function(player_id, uid):
        db.set_kv(player_id, "unlock_tip", str(uid), 1)
        return True
    # Unlock item already in bag (tutorial grants items without always adding
    # the function id) — still treat as seen on archive probe.
    if _player_owns_unlock_item(player_id, uid):
        db.set_kv(player_id, "unlock_tip", str(uid), 1)
        return True
    return False


def _player_owns_unlock_item(player_id, uid):
    try:
        from proto.net_pb2 import ItemDetail

        blob = db.get_item_detail(player_id, uid)
        if not blob:
            return False
        detail = ItemDetail()
        detail.ParseFromString(blob if isinstance(blob, (bytes, bytearray)) else blob[0])
        if detail.main_item.WhichOneof("item") == "base_item":
            return detail.main_item.base_item.num > 0
        return True
    except Exception:
        return False


def filter_new_unlock_notices(player_id, function_ids):
    """Drop tip unlocks the player already confirmed (avoid re-Notice spam)."""
    out = []
    tip_ids = _tip_unlock_ids()
    for fid in function_ids:
        if fid in tip_ids and is_confirmed(player_id, fid):
            continue
        out.append(fid)
    return out


def seed_owned_on_login(player_id):
    """Pre-mark owned unlock tips so login does not re-queue panels.

    Only marks tips whose function id is already in unlock_functions.
    Bag-only items must NOT be pre-confirmed — that blocked real
    PlayerUnlockFunctionNotice after /give all and broke Laplace gating tips.
    """
    owned = set(db.get_unlock_functions(player_id) or ())
    tip_ids = _tip_unlock_ids()
    to_mark = [uid for uid in tip_ids if uid in owned]
    if not to_mark:
        return 0
    tips = db.get_kv_ns(player_id, "unlock_tip")
    archive = db.get_kv_ns(player_id, "archive")
    # Skip work when every tip is already confirmed.
    pending = [uid for uid in to_mark if str(uid) not in tips]
    if not pending:
        return 0
    mark_confirmed_ids(
        player_id, pending, existing_tips=tips, existing_archive=archive
    )
    return len(pending)
