"""可堆叠物品按玩家粒度加锁的统一收支入口。"""

from config import Config

import logging
import threading

from proto.net_pb2 import (
    Character,
    ChatUnLockExpressionNotice,
    EBagItemTag,
    ItemDetail,
    PackNotice,
    PlayerUnlockFunctionNotice,
    PlayerLevelExpNotice,
    PlayerAbilityUnlockNotice,
    StatusCode,
)
from network.msg_id import MsgId

import utils.db as db
from utils import achieve_track
from utils.pb_create import make_item
from utils.res_loader import res

logger = logging.getLogger(__name__)

_locks = {}  # player_id -> threading.Lock
_locks_meta = threading.Lock()
_LOCKS_SOFT_MAX = 2048


def player_lock(player_id):
    """该玩家的物品读改写锁; 特殊收支(如封顶发放)自行 with 后直读 db"""
    with _locks_meta:
        lock = _locks.setdefault(player_id, threading.Lock())
        if len(_locks) > _LOCKS_SOFT_MAX:
            _prune_idle_locks_locked()
        return lock


def _prune_idle_locks_locked():
    """Drop idle locks. Caller must hold _locks_meta."""
    for pid, lock in list(_locks.items()):
        # Skip in-use locks; hold meta so setdefault cannot mint a second lock.
        if lock.acquire(blocking=False):
            try:
                _locks.pop(pid, None)
            finally:
                lock.release()


def _load(player_id, item_id):
    """锁内使用: 读出或构造 ItemDetail(带资源缺失兜底)"""
    detail = ItemDetail()
    raw = db.get_item_detail(player_id, item_id)
    if raw:
        detail.ParseFromString(raw)
    else:
        make_item(item_id, 0, player_id, detail)
        if detail.main_item.WhichOneof("item") is None:
            detail.main_item.item_id = item_id
            detail.main_item.base_item.item_id = item_id
    mark_new_item(player_id, detail)
    return detail


def get_num(player_id, item_id):
    """当前持有数量"""
    raw = db.get_item_detail(player_id, item_id)
    if not raw:
        return 0
    detail = ItemDetail()
    detail.ParseFromString(raw)
    return detail.main_item.base_item.num


def grant_character(player_id, char_id, item, pack_notice=None) -> bool:
    """获得角色: 未拥有则入库并填入 item(角色分支), 返回 False;
    已拥有则按 Character.repeat_item_i_d 转换为碎片填入 item, 返回 True。"""
    _mark_got(player_id, char_id)
    owned = False
    for blob in db.get_characters(player_id):
        c = Character()
        c.ParseFromString(blob)
        if c.character_id == char_id:
            owned = True
            break

    if not owned:
        known_items = set(db.get_claimed(player_id, "got_ids"))
        item.main_item.item_id = char_id
        item.main_item.item_tag = EBagItemTag.EBagItemTag_Card
        db.add_character(player_id, char_id, item.main_item.character)
        item.main_item.is_new = True
        if pack_notice is not None:
            _append_character_default_items(
                player_id, item.main_item.character, pack_notice, known_items
            )
        return False

    # 重复角色 → 碎片(Character.repeat_item_i_d), 缺配置回退金币101
    repeat = 0
    for e in res["Character"]["character"]["datas"]:
        if e.get("i_d") == char_id:
            repeat = int(e.get("repeat_item_i_d", 0) or 0)
            break
    item.CopyFrom(grant_single_item(player_id, repeat or 101, 1))
    return True


_item_tags = None


def _tag_of(item_id):
    global _item_tags
    if _item_tags is None:
        _item_tags = {
            e.get("i_d"): e.get("new_bag_item_tag")
            for e in res.get("Item", {}).get("item", {}).get("datas", ())
        }
    return _item_tags.get(item_id)


_character_ids = None

_player_unlock_item_ids = None
_ability_need_ids = None
_ability_track_item_ids = None


def _unlock_item_ids():
    """PlayerUnlock 中作为背包道具发放的 id。"""
    global _player_unlock_item_ids
    if _player_unlock_item_ids is None:
        rows = res["PlayerUnlock"]["player_unlock"]["datas"]
        _player_unlock_item_ids = {
            row["item_i_d"]
            for row in rows
            if isinstance(row, dict) and row.get("item_i_d")
        }
    return _player_unlock_item_ids


def _ability_need_map():
    """need_item_i_d → ability_id (cached)."""
    global _ability_need_ids
    if _ability_need_ids is None:
        _ability_need_ids = {
            row["need_item_i_d"]: row["i_d"]
            for row in res.get("Ability", {}).get("ability", {}).get("datas") or ()
            if isinstance(row, dict) and row.get("need_item_i_d") and row.get("i_d")
        }
    return _ability_need_ids


def _ability_track_items():
    """All item ids that affect ability unlock/level (need + level rewards)."""
    global _ability_track_item_ids
    if _ability_track_item_ids is None:
        ids = set()
        for row in res.get("Ability", {}).get("ability", {}).get("datas") or ():
            if not isinstance(row, dict):
                continue
            need = row.get("need_item_i_d")
            if need:
                ids.add(need)
            for li in row.get("level_info") or ():
                if isinstance(li, dict) and li.get("reward_item_i_d"):
                    ids.add(li["reward_item_i_d"])
        _ability_track_item_ids = ids
    return _ability_track_item_ids


def _is_character_item(item_id) -> bool:
    """角色 id 判定(Character.character 表存在该行): 官方对角色类奖励
    (如签到第7天 401001)下发完整 character 块, 不能按普通物品叠加。"""
    global _character_ids
    if _character_ids is None:
        _character_ids = {
            e.get("i_d")
            for e in res.get("Character", {}).get("character", {}).get("datas", ())
        }
    return _tag_of(item_id) == Config.ITEM_MGR_CARD_TAG and item_id in _character_ids


def is_player_giftable(item_id: int) -> tuple[bool, str]:
    """Whether a regular player may gift this item to another player.

    Allowed: crafting materials (Material tag) and gold coin (101).
    Blocked: characters, premium/other currencies, gear, fashion, etc.
    """
    global _character_ids
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        return False, "Invalid item id."
    if iid <= 0:
        return False, "Invalid item id."
    if _character_ids is None:
        _character_ids = {
            e.get("i_d")
            for e in res.get("Character", {}).get("character", {}).get("datas", ())
        }
    if iid in _character_ids or _is_character_item(iid):
        return False, "Characters cannot be gifted."
    gold_id = int(getattr(Config, "SUPPLY_BOX_COIN_ITEM_ID", 101) or 101)
    tag = _tag_of(iid)
    if tag is None:
        return False, f"Unknown item {iid}."
    if iid == gold_id:
        return True, ""
    if tag == int(EBagItemTag.EBagItemTag_Material):
        return True, ""
    if tag == int(EBagItemTag.EBagItemTag_Currency):
        return False, "Only gold coin can be gifted (premium currencies blocked)."
    return False, "Only crafting materials and gold coin can be gifted."


def _is_instance(detail: ItemDetail) -> bool:
    which = detail.main_item.WhichOneof("item")
    if not which:
        return False
    sub = getattr(detail.main_item, which)
    return hasattr(sub, "instance_id") and bool(sub.instance_id)


def _mark_got(player_id, item_id):
    """历史获得登记(ns=got_ids): 官方收藏界面为"曾获得过"(消耗后仍计),
    背包推导会随消耗丢失。insert-or-ignore 幂等, 天然并发安全。"""
    if not item_id:
        return False
    return db.try_claim(player_id, "got_ids", str(item_id))


def mark_new_item(player_id, detail):
    """按物品模板的历史获得记录标记本次首获，不按库存余量或实例号判断。"""
    detail.main_item.is_new = _mark_got(player_id, detail.main_item.item_id)


def _append_character_default_items(player_id, character, pack_notice, known_items):
    """把新角色创建时同时生成的默认装备/时装同步到 PackNotice。"""
    entries = []

    def _add_entry(item_id=None, instance_id=None):
        if not item_id and not instance_id:
            return
        entry = (item_id, instance_id)
        if entry not in entries:
            entries.append(entry)

    equipment = character.equipment_presets[0] if character.equipment_presets else None
    if equipment is not None:
        _add_entry(instance_id=equipment.weapon)
        for armor in equipment.armors:
            _add_entry(instance_id=armor.armor_id)
        for poster in equipment.posters:
            _add_entry(instance_id=poster.poster_id)

    outfit = character.outfit_presets[0] if character.outfit_presets else None
    if outfit is not None:
        for item_id in (
            outfit.clothes,
            outfit.ornament,
            outfit.hat,
            outfit.hair,
            outfit.pend_top,
            outfit.pend_chest,
            outfit.pend_pelvis,
            outfit.pend_up_face,
            outfit.pend_down_face,
            outfit.pend_left_hand,
            outfit.pend_right_hand,
            outfit.pend_left_foot,
            outfit.pend_right_foot,
        ):
            _add_entry(item_id=item_id)

    for item_id, instance_id in entries:
        blob = (
            db.get_item_detail(player_id, item_id)
            if item_id
            else db.get_item_detail(player_id, None, instance_id)
        )
        if not blob:
            continue
        detail = ItemDetail()
        detail.ParseFromString(blob)
        key = str(detail.main_item.item_id)
        detail.main_item.is_new = key not in known_items
        known_items.add(key)
        pack_notice.items.add().CopyFrom(detail)


def grant_single_item(player_id, item_id, num=1, pack_notice=None, rsp_items=None):
    """礼包/商店等奖励的安全发放入口:
    可堆叠物品合并入背包; 实例类(武器/映像/防具等)新分配 instance_id 单独落库。"""
    detail = ItemDetail()
    with player_lock(player_id):
        raw = db.get_item_detail(player_id, item_id)
        if raw:
            detail.ParseFromString(raw)
        gained_new = _mark_got(player_id, item_id)
        if raw and not _is_instance(detail):
            # 可堆叠: 数量合并
            if detail.main_item.WhichOneof("item") == "base_item":
                detail.main_item.base_item.num += num
            detail.main_item.is_new = gained_new
            db.set_item_detail(player_id, detail.SerializeToString(), item_id, None)
        else:
            make_item(item_id, num, player_id, detail)
            detail.main_item.is_new = gained_new
            which = detail.main_item.WhichOneof("item")
            if which and _is_instance(detail):
                db.set_item_detail(
                    player_id,
                    detail.SerializeToString(),
                    None,
                    getattr(detail.main_item, which).instance_id,
                )
            else:
                db.set_item_detail(player_id, detail.SerializeToString(), item_id, None)

    if rsp_items is not None or pack_notice is not None:
        if rsp_items is not None:
            show = ItemDetail()
            show.CopyFrom(detail)
            if detail.main_item.WhichOneof("item") == "base_item":
                show.main_item.base_item.num = num
            show.main_item.is_new = gained_new
            rsp_items.add().CopyFrom(show)
        if pack_notice is not None:
            total = ItemDetail()
            total.CopyFrom(detail)
            total.main_item.is_new = gained_new
            pack_notice.items.add().CopyFrom(total)
    return detail


_character_ids = None


def grant_items(
    player_id,
    reward_list,
    rsp_items=None,
    pack_notice=None,
    session=None,
    unlock_function_ids=None,
):
    """发放 [(item_id, num), ...]。

    rsp_items:    Rsp 中的 repeated ItemDetail, 每条填 num=本次获得数量(展示用)
    pack_notice:  PackNotice, items 填叠加后的背包总量(同步背包用);
                  传 None 且给了 session 时自动构造并 session.send(PackNotice)
    session:      仅用于自动推送 PackNotice
    unlock_function_ids: None 表示按 reward_list 中的 PlayerUnlock 道具自动
                         开启功能；传入序列时只开启该序列(用于初始教程
                         奖励中同时存在“道具已发放但功能不新增”的条目)
    返回 [叠加后的 ItemDetail, ...]
    """
    totals = []
    if not reward_list:
        return totals
    unlock_order = None
    if unlock_function_ids is None:
        unlock_candidates = _unlock_item_ids()
    else:
        unlock_order = tuple(dict.fromkeys(unlock_function_ids))
        unlock_candidates = set(unlock_order)
    unlock_ids = []
    auto_notice = None
    if pack_notice is None and session is not None:
        auto_notice = PackNotice()
        auto_notice.status = StatusCode.StatusCode_OK
        pack_notice = auto_notice
    # 不可叠加条目先在锁外路由(grant_single_item 自带同把玩家锁,
    # 不可重入, 禁止在锁内调用): 角色走角色表, 实例分配 instance_id。
    stackables = []
    for item_id, num in reward_list:
        if not item_id or num <= 0:
            continue
        if item_id in unlock_candidates and item_id not in unlock_ids:
            unlock_ids.append(item_id)
        if _is_character_item(item_id):
            det = ItemDetail()
            grant_character(
                player_id,
                item_id,
                det,
                pack_notice=pack_notice,
            )
            totals.append(det)
            if rsp_items is not None:
                gain = ItemDetail()
                gain.CopyFrom(det)
                rsp_items.add().CopyFrom(gain)
            if pack_notice is not None:
                pack_notice.items.add().CopyFrom(det)
            continue
        if _tag_of(item_id) in Config.ITEM_MGR_INSTANCE_TAGS:
            for _ in range(num):
                totals.append(
                    grant_single_item(
                        player_id,
                        item_id,
                        1,
                        pack_notice=pack_notice,
                        rsp_items=rsp_items,
                    )
                )
            continue
        stackables.append((item_id, num))
    level_exp = None
    ability_ids = _ability_need_map()
    new_abilities = []
    new_expressions = []
    new_action_items = []
    with player_lock(player_id):
        for item_id, num in stackables:
            # 玩家经验(1): 同步入玩家等级并推送 PlayerLevelExpNotice
            if item_id == 1 and session is not None:
                level_exp = db.add_player_exp(player_id, num)
            detail = _load(player_id, item_id)
            gained_new = detail.main_item.is_new
            ability_id = ability_ids.get(item_id)
            prev_num = 0
            if detail.main_item.WhichOneof("item") == "base_item":
                prev_num = detail.main_item.base_item.num
            if ability_id and prev_num == 0:
                if db.get_kv(player_id, "ability", ability_id) is None:
                    db.set_kv(player_id, "ability", ability_id, 0)
                    new_abilities.append(ability_id)
            if detail.main_item.WhichOneof("item") == "base_item":
                detail.main_item.base_item.num += num
            # Chat stickers / expressions: notify client on first unlock.
            if (
                prev_num <= 0
                and _tag_of(item_id) == EBagItemTag.EBagItemTag_Expression
            ):
                new_expressions.append(item_id)
            if prev_num <= 0:
                new_action_items.append(item_id)
            db.set_item_detail(player_id, detail.SerializeToString(), item_id, None)
            totals.append(detail)
            if rsp_items is not None:
                gain = ItemDetail()
                gain.CopyFrom(detail)
                if gain.main_item.WhichOneof("item") == "base_item":
                    gain.main_item.base_item.num = num
                gain.main_item.is_new = gained_new
                rsp_items.add().CopyFrom(gain)
            if pack_notice is not None:
                pack_notice.items.add().CopyFrom(detail)
    if level_exp is not None:
        notice = PlayerLevelExpNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.level, notice.exp = level_exp
        session.send(MsgId.PlayerLevelExpNotice, notice, 0)
        # 成就: 玩家等级达到X级(事件层状态判定, 35/36 由 achieve_track 归族)
        achieve_track.report(session, "player_level", level=level_exp[0])
    # 物品已落库且玩家物品锁已释放后再推进任务, 避免任务即时奖励重入该锁。
    if session is not None:
        for item_id, num in reward_list:
            achieve_track.report(session, "gain_item", match=item_id, amount=num)
    if unlock_order is not None:
        unlock_ids = [
            function_id for function_id in unlock_order if function_id in unlock_ids
        ]
    new_unlocks = db.add_unlock_functions(player_id, unlock_ids)
    if session is not None and new_unlocks:
        from utils import unlock_tips

        # Only tip unlocks that were never confirmed get a Notice (one-shot).
        to_notify = unlock_tips.filter_new_unlock_notices(player_id, new_unlocks)
        for function_id in to_notify:
            unlock_notice = PlayerUnlockFunctionNotice()
            unlock_notice.status = StatusCode.StatusCode_OK
            unlock_notice.unlock_functions.append(function_id)
            session.send(MsgId.PlayerUnlockFunctionNotice, unlock_notice, 0)
        # Mark after send so a later re-grant / login cannot re-spam the panel
        # even if the client never writes SetArchiveInfo for the tip title.
        unlock_tips.mark_confirmed_ids(player_id, new_unlocks)
    if auto_notice is not None and auto_notice.items:
        session.send(MsgId.PackNotice, auto_notice, 0)
    if session is not None:
        for ability_id in new_abilities:
            notice = PlayerAbilityUnlockNotice()
            notice.status = StatusCode.StatusCode_OK
            notice.ability_id = ability_id
            session.send(MsgId.PlayerAbilityUnlockNotice, notice, 0)
        if new_expressions:
            expr_notice = ChatUnLockExpressionNotice()
            expr_notice.status = StatusCode.StatusCode_OK
            expr_notice.expression_id.extend(new_expressions)
            session.send(MsgId.ChatUnLockExpressionNotice, expr_notice, 0)
        # Social emote unlock materials (Expression.expression_group need_item).
        if new_action_items:
            try:
                from utils import action_unlock

                action_unlock.on_items_gained(session, new_action_items)
            except Exception:
                logger.exception("action unlock on item grant failed")
    return totals


def owned_expression_ids(player_id):
    """Expression-tagged bag items with count > 0 (chat sticker unlocks)."""
    out = []
    for blob in db.get_item_detail(player_id) or ():
        detail = ItemDetail()
        detail.ParseFromString(blob)
        if detail.main_item.item_tag != EBagItemTag.EBagItemTag_Expression:
            continue
        if detail.main_item.WhichOneof("item") == "base_item":
            if detail.main_item.base_item.num <= 0:
                continue
        out.append(detail.main_item.item_id)
    return out


def _owned_ids_subset(player_id, item_ids):
    """Look up only the given item ids (avoids scanning a huge bag)."""
    owned = {}
    for iid in item_ids:
        blob = db.get_item_detail(player_id, iid)
        if not blob:
            continue
        detail = ItemDetail()
        detail.ParseFromString(
            blob if isinstance(blob, (bytes, bytearray)) else blob[0]
        )
        if detail.main_item.WhichOneof("item") == "base_item":
            num = int(detail.main_item.base_item.num or 0)
            if num <= 0:
                continue
            owned[iid] = num
        else:
            owned[iid] = 1
    return owned


def sync_unlock_and_ability_from_bag(
    player_id, notify=False, session=None, *, sync_unlocks=True, sync_abilities=True
):
    """Heal unlock_functions and/or ability kv from bag contents.

    ``sync_unlocks=False`` on normal login — bag unlock items must not bypass
    Tutorial's restricted unlock_function_ids. Give-all / GM repair may enable
    both. Queries only the relevant item ids (not the full bag).
    """
    added_unlocks = []
    healed_abilities = []

    if sync_unlocks:
        unlock_candidates = _unlock_item_ids()
        owned_unlocks = _owned_ids_subset(player_id, unlock_candidates)
        unlock_ids = [iid for iid in unlock_candidates if iid in owned_unlocks]
        if unlock_ids:
            added_unlocks = db.add_unlock_functions(player_id, unlock_ids)

    if sync_abilities:
        track_ids = _ability_track_items()
        owned = _owned_ids_subset(player_id, track_ids)
        for row in res.get("Ability", {}).get("ability", {}).get("datas") or ():
            if not isinstance(row, dict):
                continue
            aid = row.get("i_d")
            need = row.get("need_item_i_d")
            if not aid or not need or need not in owned:
                continue
            level = 0
            for li in row.get("level_info") or ():
                if not isinstance(li, dict):
                    continue
                reward = li.get("reward_item_i_d")
                if reward and reward in owned:
                    level = max(level, int(li.get("level") or 0))
            cur = db.get_kv(player_id, "ability", aid)
            if cur is None:
                db.set_kv(player_id, "ability", aid, level)
                healed_abilities.append(aid)
            else:
                try:
                    cur_i = int(cur)
                except (TypeError, ValueError):
                    cur_i = 0
                if level > cur_i:
                    db.set_kv(player_id, "ability", aid, level)
                    healed_abilities.append(aid)

    if notify and session is not None:
        from utils import unlock_tips

        to_notify = unlock_tips.filter_new_unlock_notices(player_id, added_unlocks)
        for function_id in to_notify:
            unlock_notice = PlayerUnlockFunctionNotice()
            unlock_notice.status = StatusCode.StatusCode_OK
            unlock_notice.unlock_functions.append(function_id)
            session.send(MsgId.PlayerUnlockFunctionNotice, unlock_notice, 0)
        if added_unlocks:
            unlock_tips.mark_confirmed_ids(player_id, added_unlocks)
        for ability_id in healed_abilities:
            notice = PlayerAbilityUnlockNotice()
            notice.status = StatusCode.StatusCode_OK
            notice.ability_id = ability_id
            session.send(MsgId.PlayerAbilityUnlockNotice, notice, 0)

    return {"unlocks": added_unlocks, "abilities": healed_abilities}


def send_owned_expression_unlocks(session):
    """Push all owned chat stickers so the client tracks unlocks after login."""
    ids = owned_expression_ids(session.player_id)
    if not ids:
        return
    notice = ChatUnLockExpressionNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.expression_id.extend(ids)
    session.send(MsgId.ChatUnLockExpressionNotice, notice, 0)


def needs_temp_pack(detail):
    """世界掉落的装备实例和材料占临时背包；货币、衣装等直接到账。"""
    return (
        _is_instance(detail)
        or detail.main_item.item_tag == EBagItemTag.EBagItemTag_Material
    )


def pickup_rewards(session, items, rsp_items, pack_notice, to_inventory=False):
    """保留掉落实例与属性，统一拾取同步；扫荡可直接入仓库。"""
    for source in items:
        item = ItemDetail()
        item.CopyFrom(source)
        item.pack_type = ItemDetail.PackType.PackType_Inventory
        instance_id = 0
        if _is_instance(item):
            mark_new_item(session.player_id, item)
            which = item.main_item.WhichOneof("item")
            instance_id = getattr(item.main_item, which).instance_id
            db.set_item_detail(
                session.player_id, item.SerializeToString(), None, instance_id
            )
            achieve_track.report(session, "gain_item", match=item.main_item.item_id)
        else:
            count = (
                item.main_item.base_item.num
                if item.main_item.WhichOneof("item") == "base_item"
                else 1
            )
            if to_inventory or not needs_temp_pack(item):
                grant_items(
                    session.player_id,
                    [(item.main_item.item_id, count)],
                    rsp_items=rsp_items,
                    pack_notice=pack_notice,
                    session=session,
                )
                continue
            # 材料先存实际库存，客户端本次只显示临时包中的获得量。
            totals = grant_items(
                session.player_id,
                [(item.main_item.item_id, count)],
                pack_notice=PackNotice(),
                session=session,
            )
            item.main_item.is_new = totals[0].main_item.is_new
        if to_inventory:
            rsp_items.add().CopyFrom(item)
            pack_notice.items.add().CopyFrom(item)
            continue
        item.pack_type = ItemDetail.PackType.PackType_TempPack
        item.main_item.temp_pack_index = len(session.temp_pack) + 1
        rsp_items.add().CopyFrom(item)
        pack_notice.items.add().CopyFrom(item)
        # 首获提示只属于本次拾取；排序、入库等临时包回放不再提示。
        item.main_item.is_new = False
        session.temp_pack.append((instance_id, item.SerializeToString()))


def consume_items(player_id, cost_list, pack_notice=None, session=None):
    """扣除 [(item_id, num), ...]: 先整体校验后统一落库(要么全扣要么不扣)。

    同种物品多条会先合并。足够则扣除并返回 True(pack_notice 填扣除后总量);
    任一不足返回 False 且不产生任何扣除。
    """
    merged = {}
    for item_id, num in cost_list:
        if not item_id or num <= 0:
            continue
        merged[item_id] = merged.get(item_id, 0) + num
    if not merged:
        return True
    with player_lock(player_id):
        details = {}
        for item_id, need in merged.items():
            raw = db.get_item_detail(player_id, item_id)
            if not raw:
                return False
            detail = ItemDetail()
            detail.ParseFromString(raw)
            if detail.main_item.base_item.num < need:
                return False
            details[item_id] = detail
        for item_id, need in merged.items():
            detail = details[item_id]
            detail.main_item.is_new = False
            detail.main_item.base_item.num -= need
            db.set_item_detail(player_id, detail.SerializeToString(), item_id, None)
            if pack_notice is not None:
                pack_notice.items.add().CopyFrom(detail)
    # Resolve session when callers omit it (many shop/craft paths).
    if session is None and any(i == 101 and n > 0 for i, n in cost_list):
        try:
            from server.scene_data import get_session

            for s in get_session():
                if s.player_id == player_id:
                    session = s
                    break
        except Exception:
            session = None
    if session is not None:
        for item_id, num in merged.items():
            if item_id == 101 and num > 0:
                achieve_track.report(session, "spend_coin", amount=num)
    return True
