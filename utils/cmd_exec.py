from network.msg_id import MsgId
import logging
import threading
import time
from typing import Optional

from proto.net_pb2 import (
    FireworksStartNotice,
    StatusCode,
    PackNotice,
    FireworksStartNotice,
    ServerSceneSyncDataNotice,
    SceneActionType,
    PlayerOfflineRsp,
    DungeonEnterRsp,
    ChangeSceneChannelRsp,
    SceneDataNotice,
    PlayerOfflineReason,
    EBagItemTag,
)

from utils.res_loader import res
from server.scene_data import get_session
import server.scene_data as scene_data
import server.notice_sync as notice_sync
import utils.db as db
import utils.item_catalog as item_catalog
from utils.pb_create import make_item
from utils.pb_create import make_SceneDataNotice
from network.remote_link import get_connected_servers

logger = logging.getLogger(__name__)


def _resolve_targets(selector, actor=None):
    """Resolve player_id / all / me / self to session objects.

    Chat commands pass the executing session as ``actor`` so the sender is
    always found even when get_session() filtering would miss them.
    """
    if selector in ("me", "self"):
        return [actor] if actor is not None else []

    online = list(get_session())
    # Prefer the live actor object when it matches.
    if actor is not None and getattr(actor, "running", False):
        if not any(s is actor or s.player_id == actor.player_id for s in online):
            online.append(actor)

    if selector == "all":
        return online

    try:
        pid = int(selector)
    except (TypeError, ValueError):
        return []

    if actor is not None and int(getattr(actor, "player_id", 0) or 0) == pid:
        return [actor]

    return [s for s in online if s.player_id == pid]


def reboot_for_banner() -> str:
    """Push the current gacha-ball window, then restart so online clients reload it."""
    from utils import admin_panel, gacha_ball

    sent = gacha_ball.push_banner_to_online()
    gacha_ball.ensure_banner_reboot()
    message = admin_panel.request_soft_reboot()
    return f"Pushed the gacha banner to {sent} online player(s). {message}"


def cmd_exec(cmd: str, actor=None) -> str:
    cmds = cmd.split(" ")
    cmds[:] = [s for s in cmds if s != ""]
    if not cmds:
        return "Empty command."
    match cmds[0]:
        case "give":  # give player_id/all/me item_id|name [num]
            return give(cmds, actor=actor)
        case "find" | "finditem" | "item":
            return find_item(cmds)
        case "search":
            return search_item(cmds)
        case "firework":
            return firework(cmds)  # firework id [dur_time] [start_time]
        case "time":
            # 时间设置为0无效
            return set_time(cmds)  # time 1-86400
        case "tp":  # 常规地图
            return changeScenechannel(cmds, actor=actor)
        case "tpd":  # 秘境
            return DungeonEnter(cmds, actor=actor)
        case "kick":
            return kick(cmds, actor=actor)
        case "link":
            return link(cmds)
        case "players":
            return players(cmds, actor=actor)
        case "save":
            pending = db.dirty_count()
            db.save("command")
            return f"Saved ({pending} pending writes)."
        case "reboot":
            return reboot_for_banner()
        case "mail":
            return mail_cmd(cmds, actor=actor)
        case "gift":
            return gift_cmd(cmds, actor=actor)
        case "announce" | "banner" | "say":
            return announce_cmd(cmds)
        case "ban" | "tempban":
            return ban_cmd(cmds, actor=actor)
        case "unban":
            return unban_cmd(cmds, actor=actor)
        case "mute":
            return mute_cmd(cmds, actor=actor)
        case "unmute":
            return unmute_cmd(cmds, actor=actor)
        case "setrole" | "setmod" | "unsetmod" | "demote":
            return role_cmd(cmds, actor=actor)
        case "role" | "whoami":
            return role_info_cmd(cmds, actor=actor)
        case "mods":
            return mods_list_cmd(cmds)
        case "debug":
            return debug_cmd(cmds)
        case "minigame" | "mg":
            return minigame_cmd(cmds, actor=actor)
        case _:
            msg = f"Unknown command: {cmds[0]}"
            logger.warning(msg)
            return msg


def debug_cmd(cmds: list) -> str:
    """debug [on|off|status] — write logs/<date>-log.json without restarting."""
    import os

    from utils import debug_log, server_options

    action = (cmds[1] if len(cmds) > 1 else "status").lower()
    env = os.environ.get("OF_DEBUG", "").strip().lower()
    env_locked = env in ("1", "true", "on", "yes", "0", "false", "off", "no")
    if action in ("on", "1", "true", "off", "0", "false"):
        if env_locked:
            debug_log.invalidate()
            state = "on" if debug_log.enabled() else "off"
            return (
                f"OF_DEBUG={env} overrides the saved setting. Debug log is {state}. "
                f"File: {debug_log.current_path()}"
            )
        server_options.set_flat("DEBUG_ENABLED", action in ("on", "1", "true"))
        debug_log.invalidate()
        state = "on" if debug_log.enabled() else "off"
        debug_log.event(
            {
                "kind": "log",
                "level": "INFO",
                "logger": "debug_log",
                "message": f"Debug log {state}",
                "error": "",
            }
        )
        return f"Debug log {state}. File: {debug_log.current_path()}"
    elif action not in ("status", ""):
        return "Usage: debug [on|off|status]"
    state = "on" if debug_log.enabled() else "off"
    return f"Debug log {state}. File: {debug_log.current_path()}"


def find_item(cmds: list) -> str:
    """find <name|id> — substring search, then closest spelling fallback."""
    if len(cmds) < 2:
        return "Usage: find <name_or_id>   (alias: finditem, item)"
    query = " ".join(cmds[1:])
    hits = item_catalog.search(query, limit=20)
    if not hits:
        return f"No items matching {query!r}. Try: search {query}"
    lines = [item_catalog.format_entry(i, n, t) for i, n, t, _ in hits]
    return f"Found {len(hits)}: " + "; ".join(lines)


def search_item(cmds: list) -> str:
    """search <name> — top 5 closest-spelling item ids (EN/CN)."""
    if len(cmds) < 2:
        return "Usage: search <name>   (top 5 closest spellings)"
    query = " ".join(cmds[1:])
    hits = item_catalog.search_closest(query, limit=5)
    if not hits:
        return f"No close matches for {query!r}."
    lines = [
        f"{rank}. {item_catalog.format_entry(i, n, t)}"
        for rank, (i, n, t, _) in enumerate(hits, start=1)
    ]
    return f"Top {len(hits)} for {query!r}:\n" + "\n".join(lines)


def link(cmds):
    servers = str(get_connected_servers())
    logger.info(servers)
    return servers


def players(cmds, actor=None):
    lines = []
    seen = set()
    for player in _resolve_targets("all", actor=actor):
        if player.player_id in seen:
            continue
        seen.add(player.player_id)
        line = f"{player.player_name}({player.player_id})"
        logger.info(line)
        lines.append(line)
    return "Players: " + (", ".join(lines) if lines else "(none)")


_GIVE_ALL_NOTICE_CHUNK = 64
_GIVE_ALL_SECTION_PAUSE_S = 0.45
_GIVE_ALL_CHUNK_PAUSE_S = 0.12
_INSTANCED_ITEM_TAGS = {
    EBagItemTag.EBagItemTag_Weapon,
    EBagItemTag.EBagItemTag_Armor,
    EBagItemTag.EBagItemTag_Poster,
    EBagItemTag.EBagItemTag_Pet,
    EBagItemTag.EBagItemTag_TreasureMap,
}
_give_all_lock = threading.Lock()
_give_all_active: set[int] = set()


def _send_pack_notice_chunks(session, items, chunk_size=_GIVE_ALL_NOTICE_CHUNK):
    """Send PackNotice in small batches so give-all cannot stall/crash the client."""
    batch = PackNotice()
    batch.status = StatusCode.StatusCode_OK
    count = 0
    for item in items:
        batch.items.add().CopyFrom(item)
        count += 1
        if count >= chunk_size:
            session.send(MsgId.PackNotice, batch, 0)
            batch = PackNotice()
            batch.status = StatusCode.StatusCode_OK
            count = 0
            time.sleep(_GIVE_ALL_CHUNK_PAUSE_S)
    if count:
        session.send(MsgId.PackNotice, batch, 0)


def _persist_give_batch(session, items, qty: int, owned_stacks: dict) -> int:
    """Write one section of items and notify the client."""
    from proto.net_pb2 import ItemDetail

    player_id = session.player_id
    chrs = {i["i_d"] for i in res["Character"]["character"]["datas"]}
    bulk_entries = []
    notice_items = []
    for tmp in items:
        iid = tmp.main_item.item_id
        if iid in chrs:
            db.add_character(player_id, iid, tmp.main_item.character)
            notice_items.append(tmp)
            continue
        tag = tmp.main_item.item_tag
        if tag not in _INSTANCED_ITEM_TAGS:
            existing = owned_stacks.get(iid)
            if existing is not None:
                merged = ItemDetail()
                merged.CopyFrom(existing)
                if tag != EBagItemTag.EBagItemTag_Fashion:
                    merged.main_item.base_item.num += max(1, int(qty))
                tmp = merged
                owned_stacks[iid] = merged
            else:
                if tag != EBagItemTag.EBagItemTag_Fashion:
                    if tmp.main_item.base_item.num <= 0:
                        tmp.main_item.base_item.num = max(1, int(qty))
                owned_stacks[iid] = tmp
            bulk_entries.append((tmp.SerializeToString(), iid, 0))
            notice_items.append(tmp)
            continue
        match tag:
            case EBagItemTag.EBagItemTag_Weapon:
                instance_id = tmp.main_item.weapon.instance_id
            case EBagItemTag.EBagItemTag_Armor:
                instance_id = tmp.main_item.armor.instance_id
            case EBagItemTag.EBagItemTag_Poster:
                instance_id = tmp.main_item.poster.instance_id
            case EBagItemTag.EBagItemTag_Pet:
                instance_id = tmp.main_item.pet.instance_id
            case EBagItemTag.EBagItemTag_TreasureMap:
                instance_id = tmp.main_item.treasure.instance_id
            case _:
                instance_id = 0
        if not instance_id:
            continue
        bulk_entries.append((tmp.SerializeToString(), 0, instance_id))
        notice_items.append(tmp)

    if bulk_entries:
        db.set_item_details_bulk(player_id, bulk_entries)
        # Bulk write skips grant_items side-effects (unlock_functions + ability
        # kv). Heal so Laplace tree / crystal upgrades stay functional.
        try:
            from utils import item_mgr

            item_mgr.sync_unlock_and_ability_from_bag(
                player_id,
                notify=False,
                session=session,
                sync_unlocks=True,
                sync_abilities=True,
            )
        except Exception:
            logger.exception("give-all unlock/ability sync failed for %s", player_id)
    if notice_items:
        _send_pack_notice_chunks(session, notice_items)
    return len(notice_items)


def _give_all_item_tags():
    tags = sorted(
        {
            row.get("new_bag_item_tag")
            for row in res["Item"]["item"]["datas"]
            if row.get("new_bag_item_tag") is not None
        }
    )
    return tags


def _give_all_worker(session, qty: int) -> None:
    """Background: grant items one bag-tag section at a time with pauses."""
    from proto.net_pb2 import ItemDetail
    from utils.item_catalog import tag_label

    player_id = session.player_id
    owned_stacks = {}
    try:
        for blob in db.get_item_detail(player_id, table="items") or ():
            detail = ItemDetail()
            detail.ParseFromString(blob)
            if detail.main_item.WhichOneof("item") == "base_item":
                owned_stacks[detail.main_item.item_id] = detail

        tags = _give_all_item_tags()
        total = 0
        for idx, tag in enumerate(tags, start=1):
            if not getattr(session, "running", True):
                logger.warning("give all aborted: session closed for %s", player_id)
                break
            section = make_item(
                0,
                max(1, int(qty)),
                player_id,
                None,
                False,
                tag_filter=tag,
            )
            if not section:
                continue
            granted = _persist_give_batch(session, section, qty, owned_stacks)
            total += granted
            logger.info(
                "give all: player %s section %s/%s tag=%s(%s) +%s (total %s)",
                player_id,
                idx,
                len(tags),
                tag,
                tag_label(tag),
                granted,
                total,
            )
            # Let the client digest PackNotice / bag updates before the next tag.
            time.sleep(_GIVE_ALL_SECTION_PAUSE_S)
        stickers = emotes = 0
        if getattr(session, "running", True):
            from utils import action_unlock

            stickers, emotes = action_unlock.grant_all(session)
        logger.info(
            "give all complete: player %s got %s items, %s stickers, %s emotes",
            player_id,
            total,
            stickers,
            emotes,
        )
        try:
            from utils import chat_cmd

            chat_cmd.notify_player(
                session,
                f"Give-all finished: {total} items, {stickers} stickers, {emotes} emotes.",
            )
        except Exception:
            pass
    except Exception:
        logger.exception("give all failed for player %s", player_id)
        try:
            from utils import chat_cmd

            chat_cmd.notify_player(session, "Give-all failed — check server log.")
        except Exception:
            pass
    finally:
        with _give_all_lock:
            _give_all_active.discard(player_id)


def _start_give_all(session, qty: int) -> str:
    """Kick off chunked give-all on a worker thread (non-blocking)."""
    player_id = session.player_id
    with _give_all_lock:
        if player_id in _give_all_active:
            return f"Give-all already running for player {player_id}."
        _give_all_active.add(player_id)
    threading.Thread(
        target=_give_all_worker,
        args=(session, qty),
        name=f"give-all-{player_id}",
        daemon=True,
    ).start()
    sections = len(_give_all_item_tags())
    return (
        f"Give-all started for player {player_id}: {sections} bag sections, "
        f"~{_GIVE_ALL_SECTION_PAUSE_S:.1f}s pause between sections. "
        "Stickers and emotes unlock when it finishes. "
        "Stay online; you will get a chat notice when it finishes."
    )


def give(cmds: list, actor=None) -> str:
    if len(cmds) < 3:
        msg = "Usage: give player_id/all/me item_id|name/all [num]"
        logger.warning(msg)
        return msg

    target_session = _resolve_targets(cmds[1], actor=actor)
    if not target_session:
        msg = "No matching players found."
        logger.warning(msg)
        return msg

    item_tok, qty, err = item_catalog.parse_item_and_qty(cmds[2:])
    if err:
        logger.warning(err)
        return err
    if item_tok is None:
        return "Usage: give player_id/all/me item_id|name/all [num]"

    if isinstance(item_tok, str) and item_tok.lower() == "all":
        resolved_id = "all"
        label = "all"
        qty = 1 if qty is None else qty
    else:
        resolved_id, label = item_catalog.resolve(str(item_tok))
        if resolved_id is None:
            # resolve() uses message "all" only for token all — already handled.
            logger.warning(label)
            return label
        qty = 1 if qty is None else int(qty)

    if resolved_id == "all":
        # Non-blocking: one worker per target, tag sections + PackNotice pauses.
        return " | ".join(_start_give_all(session, qty) for session in target_session)

    for session in target_session:
        chrs = [i["i_d"] for i in res["Character"]["character"]["datas"]]
        found = False
        for i in res["Item"]["item"]["datas"]:
            if i["i_d"] != resolved_id:
                continue
            found = True
            rsp = PackNotice()
            rsp.status = StatusCode.StatusCode_OK
            tmp = rsp.items.add()
            make_item(i["i_d"], 0, session.player_id, tmp)
            if i["i_d"] in chrs:
                db.add_character(
                    session.player_id,
                    tmp.main_item.item_id,
                    tmp.main_item.character,
                )
            else:
                if tmp.main_item.item_tag not in [
                    EBagItemTag.EBagItemTag_Weapon,
                    EBagItemTag.EBagItemTag_Armor,
                    EBagItemTag.EBagItemTag_Poster,
                    EBagItemTag.EBagItemTag_Pet,
                ]:
                    item_b = db.get_item_detail(session.player_id, i["i_d"])
                    if item_b:
                        tmp.ParseFromString(item_b)
                    tmp.main_item.base_item.num += qty
                    db.set_item_detail(
                        session.player_id, tmp.SerializeToString(), i["i_d"]
                    )
                else:
                    match tmp.main_item.item_tag:
                        case EBagItemTag.EBagItemTag_Weapon:
                            instance_id = tmp.main_item.weapon.instance_id
                        case EBagItemTag.EBagItemTag_Armor:
                            instance_id = tmp.main_item.armor.instance_id
                        case EBagItemTag.EBagItemTag_Poster:
                            instance_id = tmp.main_item.poster.instance_id
                        case EBagItemTag.EBagItemTag_Pet:
                            instance_id = tmp.main_item.pet.instance_id
                    db.set_item_detail(
                        session.player_id,
                        tmp.SerializeToString(),
                        0,
                        instance_id,
                    )
            session.send(MsgId.PackNotice, rsp, 0)
            break
        if not found:
            msg = f"Item config missing for id {resolved_id}"
            logger.warning(msg)
            return msg
    return f"Gave {label} x{qty} to {len(target_session)} player(s)."


def _resolve_mail_player_ids(selector, actor=None):
    """Resolve me/all/player_id to player ids (includes offline for mail)."""
    if selector in ("me", "self"):
        if actor is None:
            return []
        return [int(actor.player_id)]
    if selector == "all":
        return list(db.get_player_ids())
    try:
        pid = int(selector)
    except (TypeError, ValueError):
        return []
    known = set(db.get_player_ids())
    if pid in known:
        return [pid]
    if actor is not None and int(getattr(actor, "player_id", 0) or 0) == pid:
        return [pid]
    if any(s.player_id == pid for s in get_session()):
        return [pid]
    return []


def _parse_mail_attachments(tokens: list[str]):
    """Parse item tokens into [(item_id, qty), ...].

    Accepts: ``108 100``, ``108:100``, ``108x100``, or bare ``108`` (qty 1).
    """
    if not tokens:
        return [], None
    joined = " ".join(tokens).strip()
    if joined.lower() in ("-", "none", "noitem", "no-item"):
        return [], None

    attachments = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-", "none"):
            i += 1
            continue
        qty = 1
        name_tok = tok
        if ":" in tok:
            name_tok, _, q = tok.partition(":")
            try:
                qty = max(1, int(q))
            except ValueError:
                return None, f"Bad item qty in {tok!r}"
        elif "x" in tok.lower() and not tok.lstrip("+-").isdigit():
            # e.g. 108x50 — only when left side is numeric id
            left, _, right = tok.lower().partition("x")
            if left.isdigit() and right.isdigit():
                name_tok, qty = left, max(1, int(right))
        elif i + 1 < len(tokens) and tokens[i + 1].lstrip("+-").isdigit():
            try:
                qty = max(1, int(tokens[i + 1]))
                i += 1
            except ValueError:
                pass
        if str(name_tok).lstrip("+-").isdigit():
            resolved_id = int(name_tok)
            label = str(resolved_id)
        else:
            resolved_id, label = item_catalog.resolve(str(name_tok))
            if resolved_id is None:
                return None, label
        attachments.append((int(resolved_id), int(qty), label))
        i += 1
    return attachments, None


def gift_cmd(cmds: list, actor=None) -> str:
    """gift <player_id> <item_id|name> [num]

    Player-to-player transfer of crafting materials or gold coin (101).
    Deducts from the sender's bag and grants to the recipient.
    """
    from config import Config
    from utils import item_mgr

    usage = (
        "Usage: gift <player_id> <item_id|name> [num]\n"
        "  gift 1000002 gold 500\n"
        "  gift 1000002 101 100\n"
        "Only crafting materials and gold coin. No characters or premium currency."
    )
    if actor is None:
        return "gift is an in-game player command (use /gift in chat). Staff: use give."
    if len(cmds) < 3:
        return usage

    try:
        target_id = int(cmds[1])
    except (TypeError, ValueError):
        return usage
    sender_id = int(getattr(actor, "player_id", 0) or 0)
    if sender_id <= 0:
        return "No sender session."
    if target_id == sender_id:
        return "Cannot gift to yourself."
    if target_id not in set(db.get_player_ids()) and not any(
        s.player_id == target_id for s in get_session()
    ):
        return f"Player {target_id} not found."

    item_tok = cmds[2]
    qty = 1
    if len(cmds) >= 4:
        try:
            qty = max(1, int(cmds[3]))
        except (TypeError, ValueError):
            return usage
    if qty > 999999:
        return "Quantity too large (max 999999)."

    if str(item_tok).lstrip("+-").isdigit():
        item_id = int(item_tok)
        label = str(item_id)
    else:
        item_id, label = item_catalog.resolve(str(item_tok))
        if item_id is None:
            return label

    ok, reason = item_mgr.is_player_giftable(item_id)
    if not ok:
        return reason

    gold_id = int(getattr(Config, "SUPPLY_BOX_COIN_ITEM_ID", 101) or 101)
    if item_id == gold_id:
        label = label if label and label != str(item_id) else "gold"

    sender_notice = PackNotice()
    sender_notice.status = StatusCode.StatusCode_OK
    if not item_mgr.consume_items(
        sender_id, [(item_id, qty)], pack_notice=sender_notice, session=actor
    ):
        return f"Not enough {label} (need {qty})."

    try:
        actor.send(MsgId.PackNotice, sender_notice, 0)
    except Exception:
        pass

    # Deliver to recipient (online session preferred for PackNotice).
    target_session = None
    for s in get_session():
        if int(getattr(s, "player_id", 0) or 0) == target_id:
            target_session = s
            break

    try:
        item_mgr.grant_items(
            target_id,
            [(item_id, qty)],
            session=target_session,
        )
    except Exception as exc:
        # Best-effort refund if grant blows up after consume.
        logger.exception("gift grant failed; refunding %s x%s to %s", item_id, qty, sender_id)
        try:
            item_mgr.grant_items(sender_id, [(item_id, qty)], session=actor)
        except Exception:
            logger.exception("gift refund failed for %s", sender_id)
        return f"Gift failed: {exc}"

    if target_session is not None:
        try:
            from utils import chat_cmd

            sender_name = str(getattr(actor, "player_name", "") or sender_id)
            chat_cmd.notify_player(
                target_session,
                f"{sender_name} gifted you {label} x{qty}.",
            )
        except Exception:
            pass

    return f"Gifted {label} x{qty} to {target_id}."


def mail_cmd(cmds: list, actor=None) -> str:
    """mail <me|all|id> [item [num] ...] | <title> | <message>

    Examples:
      mail all 108 100 | Maintenance Reward | Thanks for playing.
      mail me 101:50 | Gift | Enjoy
      mail 1000001 | Hello | Text-only mail
    """
    usage = (
        "Usage: mail <me|all|player_id> [item [num] ...] | <title> | <message>\n"
        "  mail all 108 100 | Maintenance Reward | Thanks for your patience.\n"
        "  mail me | Hello | Text only (no items)"
    )
    raw = " ".join(cmds[1:] if cmds else [])
    if not raw.strip():
        return usage
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        return usage
    head, title, message = parts[0], parts[1], "|".join(parts[2:]).strip()
    if not title:
        return "Mail title is required."
    if not message:
        return "Mail message is required."

    head_toks = [t for t in head.split() if t]
    if not head_toks:
        return usage
    selector = head_toks[0]
    targets = _resolve_mail_player_ids(selector, actor=actor)
    if not targets:
        return "No matching players found (offline ids must exist in the DB)."

    attachments, err = _parse_mail_attachments(head_toks[1:])
    if err:
        return err

    from utils import mail_rewards

    item_pairs = [(iid, qty) for iid, qty, _ in attachments]
    labels = [f"{lab} x{qty}" for _, qty, lab in attachments] or ["(no items)"]
    sent = 0
    for pid in targets:
        try:
            mail_rewards.deliver_mail(
                pid,
                title=title,
                content=message,
                sender="Server",
                items=item_pairs,
            )
            sent += 1
        except Exception:
            logger.exception("mail deliver failed for %s", pid)
    return (
        f"Mailed {', '.join(labels)} to {sent}/{len(targets)} player(s). "
        f"Title={title!r}"
    )


def announce_cmd(cmds: list) -> str:
    """announce|banner|say <message...>  — scrolling banner to all online."""
    if len(cmds) < 2:
        return (
            "Usage: announce <message>\n"
            "  announce Server maintenance in 10 minutes.\n"
            "Aliases: banner, say"
        )
    text = " ".join(cmds[1:]).strip()
    if not text:
        return "Announcement text is required."
    from utils import announce

    fireworks = False
    if text.lower().startswith("fw:"):
        fireworks = True
        text = text[3:].strip()
    n = announce.broadcast_banner(text, fireworks=fireworks)
    return f"Announced to {n} online player(s): {text}"


def firework(cmds) -> str:
    if not 2 <= len(cmds) <= 4:
        msg = "Usage: firework id [dur_time] [start_time]"
        logger.warning(msg)
        return msg
    cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    rsp = FireworksStartNotice()
    rsp.status = StatusCode.StatusCode_OK

    fireworks_info = rsp.fireworks_info
    fireworks_info.fireworks_id = cmds[1]
    fireworks_info.fireworks_duration_time = 900
    fireworks_info.fireworks_start_time = int(time.time())
    if len(cmds) == 3:
        fireworks_info.fireworks_duration_time = cmds[2]
        fireworks_info.fireworks_start_time = int(time.time())
    if len(cmds) == 4:
        fireworks_info.fireworks_duration_time = cmds[2]
        fireworks_info.fireworks_start_time = cmds[3]
    for session in get_session():
        session.send(MsgId.FireworksStartNotice, rsp, 0)
    return f"Firework {cmds[1]} started."


def set_time(cmds) -> str:
    if not len(cmds) == 2:
        msg = "Usage: time 1-86400"
        logger.warning(msg)
        return msg
    seconds = int(cmds[1])
    if not 1 <= seconds <= 86400:
        msg = "Usage: time 1-86400"
        logger.warning(msg)
        return msg
    notice_sync.set_time_of_day(seconds)
    logger.info("Game time set to %s seconds", seconds)
    return f"Time set to {seconds}."


def changeScenechannel(cmds, actor=None) -> str:
    if len(cmds) < 3:
        msg = "Usage: tp player_id/all/me scene_id [channel_id]"
        logger.warning(msg)
        return msg
    else:
        cmds = list(
            map(
                lambda x: (
                    int(x)
                    if isinstance(x, str) and x.lstrip("+-").isdigit()
                    else x
                ),
                cmds,
            )
        )
    target_session = _resolve_targets(cmds[1], actor=actor)
    if not target_session:
        msg = "No matching players found."
        logger.warning(msg)
        return msg

    rsp = ChangeSceneChannelRsp()
    rsp.status = StatusCode.StatusCode_OK
    rsp.scene_id = cmds[2]
    if len(cmds) > 3:
        rsp.channel_label = cmds[3]
    else:
        rsp.channel_label = 0

    for session in target_session:
        session.send(MsgId.ChangeSceneChannelRsp, rsp, 0)

        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_LEAVE
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)

        rsp_scene = SceneDataNotice()
        rsp_scene.CopyFrom(make_SceneDataNotice(session))
        session.send(MsgId.SceneDataNotice, rsp_scene, 0)

        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_ENTER
        sd.player.CopyFrom(session.scene_player)
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)
    return f"Teleported {len(target_session)} player(s) to scene {cmds[2]}."


def DungeonEnter(cmds, actor=None) -> str:
    if len(cmds) < 3:
        msg = "Usage: tpd player_id/all/me dungeon_id"
        logger.warning(msg)
        return msg
    else:
        cmds = list(
            map(
                lambda x: (
                    int(x)
                    if isinstance(x, str) and x.lstrip("+-").isdigit()
                    else x
                ),
                cmds,
            )
        )
    target_session = _resolve_targets(cmds[1], actor=actor)
    if not target_session:
        msg = "No matching players found."
        logger.warning(msg)
        return msg

    for session in target_session:
        rsp = DungeonEnterRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.team.CopyFrom(session.scene_player.team)
        rsp.dungeon_data.dungeon_id = cmds[2]
        rsp.dungeon_data.enter_times = 1
        rsp.dungeon_data.char1 = session.scene_player.team.char1.char_id
        rsp.dungeon_data.char2 = session.scene_player.team.char2.char_id
        rsp.dungeon_data.char3 = session.scene_player.team.char3.char_id
        rsp.dungeon_data.last_enter_time = int(time.time())
        session.send(MsgId.DungeonEnterRsp, rsp, 0)
    return f"Entered dungeon {cmds[2]} for {len(target_session)} player(s)."


def kick(cmds: list, actor=None) -> str:
    if len(cmds) < 2:
        msg = "Usage: kick player_id/all/me"
        logger.warning(msg)
        return msg
    else:
        cmds = list(
            map(
                lambda x: (
                    int(x)
                    if isinstance(x, str) and x.lstrip("+-").isdigit()
                    else x
                ),
                cmds,
            )
        )
    import utils.admin as admin

    actor_role = admin.get_role(actor)
    selector = cmds[1]
    # Hierarchy: never kick equal/higher roles (except console kicking freely
    # when selector is not "all" — still protect admins from mods).
    if selector not in ("me", "self") and actor is not None:
        if selector == "all":
            # Filter below per-session.
            pass
        else:
            try:
                tid = int(selector)
            except (TypeError, ValueError):
                tid = None
            if tid is not None:
                target_role = admin.get_role_for_player(tid)
                if not admin.can_moderate(actor_role, target_role):
                    return (
                        f"Cannot kick {tid}: target role "
                        f"{target_role} >= your role {actor_role}."
                    )

    target_session = _resolve_targets(selector, actor=actor)
    if not target_session:
        msg = "No matching players found."
        logger.warning(msg)
        return msg
    kicked = 0
    skipped = 0
    for session in target_session:
        if actor is not None:
            t_role = admin.get_role(session)
            if not admin.can_moderate(actor_role, t_role):
                # Allow self-kick.
                if int(getattr(session, "player_id", 0) or 0) != int(
                    getattr(actor, "player_id", 0) or 0
                ):
                    skipped += 1
                    continue
        rsp = PlayerOfflineRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.reason = PlayerOfflineReason.PlayerOfflineReason_KICK
        session.send(MsgId.PlayerOfflineRsp, rsp, 0)
        # session.close() # 不能主动断开连接,不然客户端会先提示重连
        kicked += 1
    if skipped:
        return f"Kicked {kicked} player(s); skipped {skipped} (protected role)."
    return f"Kicked {kicked} player(s)."


def _parse_mod_target_duration_reason(cmds: list, *, usage: str):
    """Parse ``cmd <player_id> [duration] [reason...]``.

    Duration is optional; if the second token is not a duration it becomes
    part of the reason (permanent sanction).
    """
    import utils.moderation as moderation

    if len(cmds) < 2:
        return None, None, None, usage
    try:
        pid = int(cmds[1])
    except (TypeError, ValueError):
        return None, None, None, usage

    duration_secs = None
    reason_parts = []
    if len(cmds) >= 3:
        secs, err = moderation.parse_duration(cmds[2])
        if err is None:
            duration_secs = secs
            reason_parts = cmds[3:]
        else:
            # Not a duration token — treat remainder as reason (permanent).
            reason_parts = cmds[2:]
    reason = " ".join(reason_parts).strip()
    return pid, duration_secs, reason, None


def _moderation_guard(actor, target_id: int) -> Optional[str]:
    """Return an error string if actor cannot moderate target_id."""
    import utils.admin as admin

    actor_role = admin.get_role(actor)
    target_role = admin.get_role_for_player(int(target_id))
    if actor is not None and not admin.can_moderate(actor_role, target_role):
        return (
            f"Cannot moderate {target_id}: target role "
            f"{target_role} >= your role {actor_role}."
        )
    # Console may moderate anyone, including admins.
    if actor is None:
        return None
    return None


def ban_cmd(cmds: list, actor=None) -> str:
    """ban <player_id> [duration] [reason...]

    Examples:
      ban 1000001
      ban 1000001 2h Griefing
      ban 1000001 7d Cheating
      tempban 1000001 30m
    """
    import utils.admin as admin
    import utils.moderation as moderation

    usage = (
        "Usage: ban <player_id> [duration] [reason...]\n"
        "  ban 1000001\n"
        "  ban 1000001 2h Griefing\n"
        "  Duration: 30s 5m 2h 1d 1w  or permanent (omit)"
    )
    pid, duration_secs, reason, err = _parse_mod_target_duration_reason(
        cmds, usage=usage
    )
    if err:
        return err
    guard = _moderation_guard(actor, pid)
    if guard:
        return guard
    # Mods may only apply timed bans unless they are admins.
    if (
        actor is not None
        and admin.get_role(actor) == admin.ROLE_MOD
        and duration_secs is None
    ):
        return "Mods must supply a duration (e.g. ban <id> 2h reason). Permanent bans are admin-only."

    data = moderation.set_ban(
        pid,
        duration_secs=duration_secs,
        reason=reason,
        by=admin.actor_id(actor),
    )
    kicked = moderation.kick_online(pid, reason or "Banned")
    return (
        f"Banned {pid} ({moderation.format_sanction(data)}); "
        f"kicked {kicked} online session(s)."
    )


def unban_cmd(cmds: list, actor=None) -> str:
    import utils.moderation as moderation

    if len(cmds) < 2:
        return "Usage: unban <player_id>"
    try:
        pid = int(cmds[1])
    except (TypeError, ValueError):
        return "Usage: unban <player_id>"
    guard = _moderation_guard(actor, pid)
    if guard:
        return guard
    if not moderation.clear_ban(pid):
        return f"Player {pid} is not banned."
    return f"Unbanned {pid}."


def mute_cmd(cmds: list, actor=None) -> str:
    """mute <player_id> [duration] [reason...]"""
    import utils.admin as admin
    import utils.moderation as moderation

    usage = (
        "Usage: mute <player_id> [duration] [reason...]\n"
        "  mute 1000001\n"
        "  mute 1000001 30m Spam\n"
        "  Duration: 30s 5m 2h 1d 1w  or permanent (omit)"
    )
    pid, duration_secs, reason, err = _parse_mod_target_duration_reason(
        cmds, usage=usage
    )
    if err:
        return err
    guard = _moderation_guard(actor, pid)
    if guard:
        return guard

    data = moderation.set_mute(
        pid,
        duration_secs=duration_secs,
        reason=reason,
        by=admin.actor_id(actor),
    )
    notified = 0
    for session in list(get_session()):
        if int(getattr(session, "player_id", 0) or 0) == pid:
            moderation.notify_mute(session, data)
            notified += 1
    return (
        f"Muted {pid} ({moderation.format_sanction(data)}); "
        f"notified {notified} online session(s)."
    )


def unmute_cmd(cmds: list, actor=None) -> str:
    import utils.moderation as moderation

    if len(cmds) < 2:
        return "Usage: unmute <player_id>"
    try:
        pid = int(cmds[1])
    except (TypeError, ValueError):
        return "Usage: unmute <player_id>"
    guard = _moderation_guard(actor, pid)
    if guard:
        return guard
    if not moderation.clear_mute(pid):
        return f"Player {pid} is not muted."
    return f"Unmuted {pid}."


def role_cmd(cmds: list, actor=None) -> str:
    """setrole <player_id> <mod|player>  |  setmod <id>  |  unsetmod <id>"""
    import utils.admin as admin

    verb = cmds[0].lower()
    if verb in ("setmod",):
        if len(cmds) < 2:
            return "Usage: setmod <player_id>"
        try:
            pid = int(cmds[1])
        except (TypeError, ValueError):
            return "Usage: setmod <player_id>"
        return admin.set_mod(pid)

    if verb in ("unsetmod", "demote"):
        if len(cmds) < 2:
            return "Usage: unsetmod <player_id>"
        try:
            pid = int(cmds[1])
        except (TypeError, ValueError):
            return "Usage: unsetmod <player_id>"
        return admin.unset_mod(pid)

    if len(cmds) < 3:
        return "Usage: setrole <player_id> <mod|player>"
    try:
        pid = int(cmds[1])
    except (TypeError, ValueError):
        return "Usage: setrole <player_id> <mod|player>"
    role = cmds[2].lower()
    if role in ("mod", "moderator", "mods"):
        return admin.set_mod(pid)
    if role in ("player", "user", "none", "default"):
        return admin.unset_mod(pid)
    if role in ("admin", "administrator"):
        return "Admins are managed in admin.json (host only)."
    return "Usage: setrole <player_id> <mod|player>"


def role_info_cmd(cmds: list, actor=None) -> str:
    import utils.admin as admin

    if len(cmds) >= 2:
        try:
            pid = int(cmds[1])
        except (TypeError, ValueError):
            return "Usage: role [player_id]"
        return f"Player {pid} role: {admin.get_role_for_player(pid)}"
    if actor is None:
        return "Console role: admin"
    return (
        f"You are {admin.get_role(actor)} "
        f"(player_id={getattr(actor, 'player_id', 0)})."
    )


def mods_list_cmd(cmds: list) -> str:
    import utils.admin as admin

    mods = admin.list_mods()
    if not mods:
        return "No moderators configured."
    lines = []
    for m in mods:
        pid = m.get("player_id", "?")
        name = m.get("player_name") or m.get("username") or ""
        lines.append(f"{pid}" + (f" ({name})" if name else ""))
    return f"Moderators ({len(lines)}): " + ", ".join(lines)


_MINIGAME_NAMES = {
    12000: "Café / 咖啡厅",
    12001: "Hot Pot / 火锅店",
    12002: "Christmas House / 圣诞屋",
    12003: "Reunion Dinner / 年夜饭",
}


def minigame_cmd(cmds: list, actor=None) -> str:
    """minigame list | open [id|all] [me/all/player_id]

    TODO(minigame): Disabled — restaurant/seasonal minigames do not work yet.
    Kept for when Config.MINIGAME_EVERGREEN_ALL is turned back on.
    """
    from config import Config

    if not getattr(Config, "MINIGAME_EVERGREEN_ALL", False):
        return (
            "Minigames disabled (TODO): Café/Hot Pot/Christmas/Reunion are not "
            "working yet. Set MINIGAME_EVERGREEN_ALL when fixed."
        )

    from utils import minigame_season

    sub = (cmds[1] if len(cmds) > 1 else "list").lower()
    if sub in ("list", "ls", "help", "disabled"):
        lines = [
            f"{aid} {_MINIGAME_NAMES.get(aid, '')}".strip()
            for aid in minigame_season.seasonal_ids()
        ]
        return (
            "Minigames: "
            + (", ".join(lines) if lines else "(none)")
            + " | open with: minigame open [id|all]"
        )

    if sub not in ("open", "start", "unlock"):
        return "Usage: minigame list | open [id|all] [me/all/player_id]"

    aid_token = cmds[2] if len(cmds) > 2 else "all"
    target_sel = cmds[3] if len(cmds) > 3 else "me"
    if aid_token.lower() in ("me", "self", "all") and len(cmds) == 3:
        # `minigame open me` → all activities for me
        if aid_token.lower() != "all" or target_sel == "me":
            target_sel = aid_token
            aid_token = "all"

    if aid_token.lower() in ("all", "*"):
        aids = list(minigame_season.seasonal_ids())
    else:
        try:
            aids = [int(aid_token)]
        except ValueError:
            return f"Bad activity id: {aid_token!r}"

    targets = _resolve_targets(target_sel, actor=actor)
    if not targets:
        return "No matching players (use me/all/player_id)."
    hall = int(getattr(Config, "GAME_HALL_UNLOCK_FUNCTION_ID", 100000043) or 0)
    for session in targets:
        minigame_season.send_open_notice(session, aids)
        if hall:
            db.add_unlock_functions(session.player_id, (hall,))
    names = ", ".join(f"{a}({_MINIGAME_NAMES.get(a, '?')})" for a in aids)
    return (
        f"Opened minigames [{names}] for {len(targets)} player(s). "
        "Fully restart the client, then Game Select → Restaurant / "
        "Arcade Mini-Games (not Team Game — that lobby is Coming soon)."
    )