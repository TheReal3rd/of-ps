"""Player action / emote unlock persistence and client sync.

Study / catcher unlocks live in ``player_kv`` (ns=actions, k=ids) as
``actionId:expireMs``. Permanent unlocks are derived from Expression config
(free / owned need_item / finished achieve conditions) and pushed via
``AchieveActionUnLockNotice`` (action_id_lst + study_action).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Iterable

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import (
    AchieveActionUnLockNotice,
    SendActionStudyNotice,
    StatusCode,
)
import utils.db as db
from utils.res_loader import res

logger = logging.getLogger(__name__)

_KV_NS = "actions"
_KV_STUDY = "ids"
_KV_PERM = "permanent"

_INDEX = None  # cached Expression indexes


def _now_ms() -> int:
    return int(time.time() * 1000)


def _study_ttl_sec() -> int:
    try:
        return max(60, int(getattr(Config, "ACTION_VALID_SECONDS", 86400) or 86400))
    except (TypeError, ValueError):
        return 86400


def _build_index():
    global _INDEX
    if _INDEX is not None:
        return _INDEX

    free: set[int] = set()
    # Permanent unlock materials (expression_group need_item), not catcher.
    item_to_actions: dict[int, set[int]] = {}
    cond_to_actions: dict[int, set[int]] = {}
    catcher_items: set[int] = set()
    all_actions: set[int] = set()
    study_actions: set[int] = set()  # learnable by watchers (is_study)

    for row in res.get("Expression", {}).get("expression", {}).get("datas") or ():
        if not isinstance(row, dict):
            continue
        for g in row.get("expression_group_info") or ():
            if not isinstance(g, dict):
                continue
            aid = int(g.get("action_i_d") or 0)
            if not aid:
                continue
            all_actions.add(aid)
            if g.get("is_study"):
                study_actions.add(aid)
            need = int(g.get("need_item_i_d") or 0)
            cond = int(g.get("achieve_condition_i_d") or 0)
            if need:
                item_to_actions.setdefault(need, set()).add(aid)
            if cond:
                cond_to_actions.setdefault(cond, set()).add(aid)
            if not need and not cond:
                free.add(aid)

    for row in res.get("Expression", {}).get("catcher", {}).get("datas") or ():
        if not isinstance(row, dict):
            continue
        aid = int(row.get("action_i_d") or 0)
        need = int(row.get("need_item_i_d") or 0)
        if need:
            catcher_items.add(need)
        if aid:
            all_actions.add(aid)

    _INDEX = {
        "free": free,
        "item_to_actions": item_to_actions,
        "cond_to_actions": cond_to_actions,
        "catcher_items": catcher_items,
        "all_actions": all_actions,
        "study_actions": study_actions,
    }
    return _INDEX


def invalidate_index() -> None:
    global _INDEX
    _INDEX = None


def load_study_map(player_id: int, *, prune: bool = True) -> dict[int, int]:
    """Return {action_id: expire_ms} for non-expired study unlocks."""
    raw = db.get_kv(player_id, _KV_NS, _KV_STUDY, b"") or b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    text = raw.decode("utf-8", errors="ignore").strip()
    now = _now_ms()
    out: dict[int, int] = {}
    dirty = False
    if text:
        for entry in text.split(","):
            entry = entry.strip()
            if ":" not in entry:
                continue
            aid_s, exp_s = entry.split(":", 1)
            try:
                aid = int(aid_s)
                exp = int(exp_s)
            except ValueError:
                dirty = True
                continue
            # Accept legacy seconds-based expires (pre-ms) by promoting them.
            if 0 < exp < 10_000_000_000:
                exp *= 1000
                dirty = True
            if exp > now:
                out[aid] = exp
            else:
                dirty = True
    if prune and dirty:
        save_study_map(player_id, out)
    return out


def save_study_map(player_id: int, actions: dict[int, int]) -> None:
    now = _now_ms()
    kept = {int(a): int(e) for a, e in actions.items() if int(e) > now}
    payload = ",".join(f"{a}:{e}" for a, e in sorted(kept.items())).encode("utf-8")
    db.set_kv(player_id, _KV_NS, _KV_STUDY, payload)


def unlock_study(player_id: int, action_id: int, duration_sec: int | None = None) -> int:
    """Persist a timed study unlock; returns expire_ms."""
    from utils import item_mgr

    aid = int(action_id)
    ttl = int(duration_sec) if duration_sec is not None else _study_ttl_sec()
    expire_ms = _now_ms() + max(60, ttl) * 1000
    with item_mgr.player_lock(player_id):
        actions = load_study_map(player_id, prune=True)
        actions[aid] = max(int(actions.get(aid) or 0), expire_ms)
        save_study_map(player_id, actions)
        return actions[aid]


def study_expire_ms(player_id: int, action_id: int) -> int:
    return int(load_study_map(player_id, prune=False).get(int(action_id), 0) or 0)


def is_study_action(action_id: int) -> bool:
    """True when Expression marks the action as learnable by onlookers."""
    return int(action_id or 0) in _build_index()["study_actions"]


# Active learn offers from recent SendAction broadcasts:
# (scene_id, channel_id, action_id) -> expire_ms
_offers_lock = threading.RLock()
_study_offers: dict[tuple[int, int, int], int] = {}


def study_offer_end_ms(player_id: int, action_id: int) -> int:
    """end_time for SendActionNotice: how long nearby players may learn it.

    Returns 0 when the action is not learnable. Uses the performer's own
    timed unlock when active, otherwise a fresh ACTION_VALID_SECONDS window.
    """
    if not is_study_action(action_id):
        return 0
    return study_expire_ms(player_id, action_id) or (
        _now_ms() + _study_ttl_sec() * 1000
    )


def register_study_offer(
    scene_id: int, channel_id: int, action_id: int, end_ms: int
) -> None:
    """Record that nearby players may ActionStudy this action until end_ms."""
    if end_ms <= 0 or not is_study_action(action_id):
        return
    key = (int(scene_id), int(channel_id), int(action_id))
    now = _now_ms()
    with _offers_lock:
        # Drop expired offers opportunistically.
        stale = [k for k, exp in _study_offers.items() if exp <= now]
        for k in stale[:200]:
            _study_offers.pop(k, None)
        prev = int(_study_offers.get(key) or 0)
        _study_offers[key] = max(prev, int(end_ms))


def consume_study_offer(
    scene_id: int, channel_id: int, action_id: int
) -> bool:
    """True if an active learn offer exists for this scene/channel/action."""
    key = (int(scene_id), int(channel_id), int(action_id))
    now = _now_ms()
    with _offers_lock:
        exp = int(_study_offers.get(key) or 0)
        if exp <= now:
            _study_offers.pop(key, None)
            return False
        return True


def is_study_active(player_id: int, action_id: int) -> bool:
    return study_expire_ms(player_id, action_id) > _now_ms()


def _load_permanent_extra(player_id: int) -> set[int]:
    raw = db.get_kv(player_id, _KV_NS, _KV_PERM, b"") or b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    text = raw.decode("utf-8", errors="ignore").strip()
    out: set[int] = set()
    if not text:
        return out
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            continue
    return out


def add_permanent(player_id: int, action_ids: Iterable[int]) -> list[int]:
    """Mark actions as permanently unlocked (kv + return newly added)."""
    from utils import item_mgr

    with item_mgr.player_lock(player_id):
        cur = _load_permanent_extra(player_id)
        added = []
        for aid in action_ids:
            a = int(aid or 0)
            if not a or a in cur:
                continue
            cur.add(a)
            added.append(a)
        if added:
            db.set_kv(
                player_id,
                _KV_NS,
                _KV_PERM,
                ",".join(str(a) for a in sorted(cur)).encode("utf-8"),
            )
        return added


def permanent_unlocked_actions(player_id: int) -> list[int]:
    """Actions the client should treat as permanently unlocked."""
    from utils import item_mgr
    import utils.db as db

    idx = _build_index()
    unlocked: set[int] = set(idx["free"])
    unlocked |= _load_permanent_extra(player_id)

    need_items = list(idx["item_to_actions"].keys())
    if need_items:
        owned = item_mgr._owned_ids_subset(player_id, need_items)
        for iid, actions in idx["item_to_actions"].items():
            if iid in owned:
                unlocked |= set(actions)

    # Batch-load ach f:* finish flags once instead of N get_kv round-trips.
    cond_map = idx["cond_to_actions"]
    if cond_map:
        finished = db.get_kv_ns(player_id, "ach")
        for cond, actions in cond_map.items():
            if finished.get(f"f:{cond}"):
                unlocked |= set(actions)

    return sorted(unlocked)


def _expression_need_item_actions(item_id: int) -> list[int]:
    """Permanent unlocks tied to owning/gaining an expression need_item."""
    out = []
    for row in res.get("Expression", {}).get("expression", {}).get("datas") or ():
        if not isinstance(row, dict):
            continue
        for g in row.get("expression_group_info") or ():
            if not isinstance(g, dict):
                continue
            if int(g.get("need_item_i_d") or 0) != int(item_id):
                continue
            aid = int(g.get("action_i_d") or 0)
            if aid:
                out.append(aid)
    return out


def catcher_action_for_item(item_id: int) -> int | None:
    for row in res.get("Expression", {}).get("catcher", {}).get("datas") or ():
        if not isinstance(row, dict):
            continue
        if int(row.get("need_item_i_d") or 0) == int(item_id):
            aid = int(row.get("action_i_d") or 0)
            return aid or None
    return None


def actions_for_achieve(achieve_id: int) -> list[int]:
    idx = _build_index()
    return sorted(idx["cond_to_actions"].get(int(achieve_id), ()))


def build_notice(
    player_id: int,
    *,
    permanent: Iterable[int] | None = None,
    study: dict[int, int] | None = None,
) -> AchieveActionUnLockNotice:
    notice = AchieveActionUnLockNotice()
    notice.status = StatusCode.StatusCode_OK
    if permanent is None:
        permanent = permanent_unlocked_actions(player_id)
    notice.action_id_lst.extend(int(a) for a in permanent)
    if study is None:
        study = load_study_map(player_id, prune=True)
    for aid, exp in study.items():
        notice.study_action[int(aid)] = int(exp)
    return notice


def send_notice(
    session,
    *,
    permanent: Iterable[int] | None = None,
    study: dict[int, int] | None = None,
    full: bool = False,
) -> None:
    """Push AchieveActionUnLockNotice.

    Always include the full permanent list + active study map so clients that
    replace (instead of merge) unlock state cannot wipe prior unlocks.
    ``permanent`` / ``study`` args are accepted for callers but the payload is
    authoritative from storage.
    """
    if session is None:
        return
    # Touch optional args so callers stay valid; payload is always full sync.
    _ = permanent
    _ = study
    _ = full
    notice = build_notice(session.player_id)
    if not notice.action_id_lst and not notice.study_action:
        # Still send an empty OK notice on explicit login so the client clears
        # stale timers after everything expired.
        if not full:
            return
    session.send(MsgId.AchieveActionUnLockNotice, notice, 0)


def grant_all(session) -> tuple[int, int]:
    """Unlock every chat sticker and every emote. Returns (stickers, emotes)."""
    from proto.net_pb2 import ChatUnLockExpressionNotice, EBagItemTag

    if session is None:
        return 0, 0
    sticker_ids = sorted(
        {
            int(row["i_d"])
            for row in res.get("Item", {}).get("item", {}).get("datas") or ()
            if isinstance(row, dict)
            and row.get("i_d")
            and row.get("new_bag_item_tag") == int(EBagItemTag.EBagItemTag_Expression)
        }
    )
    emote_ids = sorted(_build_index()["all_actions"])
    add_permanent(session.player_id, emote_ids)
    send_notice(session, full=True)
    for start in range(0, len(sticker_ids), 100):
        notice = ChatUnLockExpressionNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.expression_id.extend(sticker_ids[start : start + 100])
        session.send(MsgId.ChatUnLockExpressionNotice, notice, 0)
    return len(sticker_ids), len(emote_ids)


def send_login_unlocks(session) -> None:
    """Full action/emote unlock snapshot after bag PackNotice."""
    if session is None:
        return
    # Prune expired study rows so login payload matches playable state.
    load_study_map(session.player_id, prune=True)
    send_notice(session, full=True)


def notify_study_unlock(session, action_id: int, expire_ms: int) -> None:
    if session is None:
        return
    send_notice(session, study={int(action_id): int(expire_ms)}, full=True)
    # Scene cue used by some clients for the learn VFX / timer.
    tip = SendActionStudyNotice()
    tip.status = StatusCode.StatusCode_OK
    tip.action_id = int(action_id)
    tip.from_player_id = session.player_id
    tip.from_player_name = getattr(session, "player_name", "") or ""
    tip.end_time = int(expire_ms)
    session.send(MsgId.SendActionStudyNotice, tip, 0)


def on_items_gained(session, item_ids: Iterable[int]) -> None:
    """When expression unlock materials are gained, push permanent unlocks."""
    if session is None:
        return
    newly = []
    for iid in item_ids:
        newly.extend(_expression_need_item_actions(int(iid)))
    if not newly:
        return
    add_permanent(session.player_id, newly)
    send_notice(session, permanent=newly, full=True)


def on_achieve_finished(session, achieve_id: int) -> None:
    actions = actions_for_achieve(achieve_id)
    if not actions or session is None:
        return
    add_permanent(session.player_id, actions)
    send_notice(session, permanent=actions, full=True)
