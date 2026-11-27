"""Offline player.db admin helpers for the Config Manager GUI.

Operates on the on-disk SQLite file (Config.DB_PATH). When of-ps is running
with IN_MEMORY=True, stop the server before write ops or changes will be
overwritten on the next memory→disk snapshot.
"""

from __future__ import annotations

import json
import os
import pickle
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from config import Config

# Known per-player tables (also discovered dynamically at wipe time).
PLAYER_TABLES: Tuple[str, ...] = (
    "characters",
    "items",
    "items_s",
    "quests",
    "chapters",
    "treasure_box",
    "month_card",
    "garden_info",
    "life_info",
    "mail",
    "friend",
    "achieve",
    "instance",
    "bless_tree",
    "ability_tree",
    "collections",
    "gacha_record",
    "gacha_guarantee",
    "furnitures",
    "areas",
    "challenges",
    "dungeons",
    "boss_rush_info",
    "player_kv",
    "claimed_rewards",
    "photo_shares",
    "redeem_code_uses",
    "turntable_record",
)

# Global player_kv (player_id=0) blobs that embed per-player state.
_GLOBAL_KV_KEYS: Tuple[Tuple[str, str], ...] = (
    ("photo_share", "snapshot"),
    ("mp_teams", "snapshot"),
    ("chat_history", "0"),
    ("chat_history", "1"),
)

PROFILE_COLS = (
    "player_id",
    "player_name",
    "level",
    "exp",
    "world_level",
    "sex",
    "is_online",
    "register_time",
    "create_time",
    "last_login_time",
    "character_id",
    "head",
    "sign",
)


def db_path() -> Path:
    raw = getattr(Config, "DB_PATH", "./player.db") or "./player.db"
    p = Path(raw)
    if not p.is_absolute():
        p = Path(__file__).resolve().parents[1] / p
    return p


def server_may_be_running() -> bool:
    """Best-effort check for a live of-ps main.py process."""
    try:
        import subprocess

        out = subprocess.check_output(
            ["pgrep", "-af", "of-ps-main/venv/bin/python main.py"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return bool(out.strip())
    except Exception:
        try:
            import subprocess

            out = subprocess.check_output(
                ["pgrep", "-af", "main.py"],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            return "of-ps" in out or "Overfield" in out or "player.db" in out
        except Exception:
            return False


def _connect(readonly: bool = False) -> sqlite3.Connection:
    path = db_path()
    if not path.exists():
        raise FileNotFoundError(f"player.db not found: {path}")
    if readonly:
        uri = f"file:{path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    else:
        conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _table_names(conn: sqlite3.Connection) -> List[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    ]


def _table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [d[1] for d in conn.execute(f"PRAGMA table_info({table})")]


def _existing_player_tables(conn: sqlite3.Connection) -> List[str]:
    """Every user table that has a player_id column (except players itself)."""
    out: List[str] = []
    seen = set()
    for table in _table_names(conn):
        if table in ("players", "users", "sqlite_sequence", "redeem_codes"):
            continue
        cols = _table_columns(conn, table)
        if "player_id" not in cols:
            continue
        out.append(table)
        seen.add(table)
    # Keep declared order first for stable logs, then any extras.
    ordered = [t for t in PLAYER_TABLES if t in seen]
    ordered.extend(t for t in out if t not in seen)
    return ordered


def _count_player_refs(conn: sqlite3.Connection, player_id: int) -> Dict[str, int]:
    """Count remaining rows that still mention this player."""
    leftover: Dict[str, int] = {}
    for table in _table_names(conn):
        if table.startswith("sqlite_"):
            continue
        cols = set(_table_columns(conn, table))
        if table == "players" and "player_id" in cols:
            n = conn.execute(
                "SELECT COUNT(*) FROM players WHERE player_id=?", (player_id,)
            ).fetchone()[0]
            if n:
                leftover["players"] = n
            continue
        if table == "users":
            n = conn.execute(
                "SELECT COUNT(*) FROM users WHERE id=?", (player_id,)
            ).fetchone()[0]
            if n:
                leftover["users"] = n
            continue
        for col in (
            "player_id",
            "friend_id",
            "target_player_id",
            "liker_player_id",
            "from_player_id",
            "to_player_id",
        ):
            if col not in cols:
                continue
            n = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (player_id,)
            ).fetchone()[0]
            if n:
                leftover[f"{table}.{col}"] = n
    return leftover


def _scrub_global_kv(conn: sqlite3.Connection, player_id: int) -> Dict[str, int]:
    """Remove this player from global snapshots (photo share, chat, mp teams)."""
    scrubbed: Dict[str, int] = {}
    pid = int(player_id)

    def _drop_pid_keys(mapping: Any) -> int:
        if not isinstance(mapping, dict):
            return 0
        removed = 0
        for key in list(mapping.keys()):
            try:
                key_pid = int(key)
            except (TypeError, ValueError):
                continue
            if key_pid == pid:
                mapping.pop(key, None)
                removed += 1
        return removed

    for ns, key in _GLOBAL_KV_KEYS:
        row = conn.execute(
            "SELECT v FROM player_kv WHERE player_id=0 AND ns=? AND k=?",
            (ns, key),
        ).fetchone()
        if not row or row[0] is None:
            continue
        try:
            data = pickle.loads(row[0])
        except Exception:
            continue
        changed = 0
        if ns == "photo_share" and isinstance(data, dict):
            photos = data.get("photos") or {}
            if isinstance(photos, dict):
                for code, rec in list(photos.items()):
                    if not isinstance(rec, dict):
                        continue
                    if int(rec.get("player_id") or 0) == pid:
                        photos.pop(code, None)
                        changed += 1
                        continue
                    # Strip likes/favorites by this player on others' photos.
                    for field in ("likes", "favorites"):
                        bag = rec.get(field)
                        if isinstance(bag, (set, list, tuple)):
                            before = len(bag)
                            cleaned = [x for x in bag if int(x) != pid]
                            if isinstance(bag, set):
                                rec[field] = set(cleaned)
                            else:
                                rec[field] = cleaned
                            changed += before - len(cleaned)
            for field in (
                "extra_upload_grid",
                "express_address",
                "wish_lists",
                "week_send_count",
                "sp_state",
            ):
                changed += _drop_pid_keys(data.get(field))
            data["photos"] = photos
        elif ns == "chat_history" and isinstance(data, list):
            before = len(data)
            data = [
                msg
                for msg in data
                if not (
                    isinstance(msg, dict) and int(msg.get("player_id") or 0) == pid
                )
            ]
            changed += before - len(data)
        elif ns == "mp_teams" and isinstance(data, dict):
            changed += _drop_pid_keys(data.get("player_team"))
            teams = data.get("teams")
            if isinstance(teams, dict):
                for tid, team in list(teams.items()):
                    if not isinstance(team, dict):
                        continue
                    members = team.get("members") or team.get("player_ids") or []
                    if isinstance(members, (list, tuple, set)):
                        if pid in {int(x) for x in members}:
                            teams.pop(tid, None)
                            changed += 1
                    owner = team.get("owner_id") or team.get("leader_id") or team.get(
                        "player_id"
                    )
                    try:
                        if owner is not None and int(owner) == pid:
                            teams.pop(tid, None)
                            changed += 1
                    except (TypeError, ValueError):
                        pass
        if changed:
            conn.execute(
                "INSERT OR REPLACE INTO player_kv (player_id, ns, k, v) VALUES (0, ?, ?, ?)",
                (ns, key, pickle.dumps(data)),
            )
            scrubbed[f"kv0:{ns}/{key}"] = changed
    return scrubbed


def _unlock_count(blob: Any) -> int:
    if blob is None:
        return 0
    try:
        data = pickle.loads(blob)
        return len(data) if isinstance(data, (list, tuple, set)) else 0
    except Exception:
        return -1


def _fmt_ts(value: Any) -> str:
    if value is None:
        return ""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return str(value)
    # last_login_time is often ms
    if n > 10_000_000_000:
        n = n // 1000
    try:
        return datetime.fromtimestamp(n, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(value)


def list_players() -> List[Dict[str, Any]]:
    conn = _connect(readonly=True)
    try:
        tables = _existing_player_tables(conn)
        rows = conn.execute(
            f"SELECT {', '.join(PROFILE_COLS)}, unlock_functions FROM players "
            "ORDER BY player_id"
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            pid = int(row["player_id"])
            user = conn.execute(
                "SELECT username FROM users WHERE id=?", (pid,)
            ).fetchone()
            counts = {}
            for table in ("quests", "characters", "items", "items_s", "player_kv"):
                if table not in tables:
                    continue
                counts[table] = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE player_id=?", (pid,)
                ).fetchone()[0]
            out.append(
                {
                    "player_id": pid,
                    "player_name": row["player_name"] or "",
                    "username": (user["username"] if user else "") or "",
                    "level": int(row["level"] or 0),
                    "exp": int(row["exp"] or 0),
                    "world_level": int(row["world_level"] or 0),
                    "is_online": int(row["is_online"] or 0),
                    "unlocks": _unlock_count(row["unlock_functions"]),
                    "quests": counts.get("quests", 0),
                    "characters": counts.get("characters", 0),
                    "items": counts.get("items", 0) + counts.get("items_s", 0),
                    "kv": counts.get("player_kv", 0),
                    "last_login": _fmt_ts(row["last_login_time"]),
                    "register_time": _fmt_ts(row["register_time"]),
                }
            )
        return out
    finally:
        conn.close()


def player_detail(player_id: int) -> Dict[str, Any]:
    conn = _connect(readonly=True)
    try:
        row = conn.execute(
            "SELECT * FROM players WHERE player_id=?", (player_id,)
        ).fetchone()
        if not row:
            raise KeyError(f"player {player_id} not found")
        profile = {k: row[k] for k in row.keys() if k not in ("unlock_functions", "team")}
        unlocks: List[int] = []
        try:
            unlocks = list(pickle.loads(row["unlock_functions"]) or [])
        except Exception:
            unlocks = []
        team = None
        try:
            team = list(pickle.loads(row["team"]) or [])
        except Exception:
            team = None
        user = conn.execute(
            "SELECT id, username FROM users WHERE id=?", (player_id,)
        ).fetchone()
        tables = _existing_player_tables(conn)
        counts = {}
        for table in tables:
            counts[table] = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE player_id=?", (player_id,)
            ).fetchone()[0]
        # Quest status histogram when protobuf available.
        quest_status: Dict[str, int] = {}
        try:
            from proto.net_pb2 import Quest, QuestStatus

            status_names = {v: k for k, v in QuestStatus.items()}
            for (blob,) in conn.execute(
                "SELECT quest_blob FROM quests WHERE player_id=?", (player_id,)
            ):
                q = Quest()
                q.ParseFromString(blob)
                name = status_names.get(q.status, str(q.status))
                quest_status[name] = quest_status.get(name, 0) + 1
        except Exception:
            quest_status = {"(unavailable)": counts.get("quests", 0)}
        char_levels: List[Dict[str, int]] = []
        try:
            from proto.net_pb2 import Character

            for (blob,) in conn.execute(
                "SELECT character_blob FROM characters WHERE player_id=? LIMIT 40",
                (player_id,),
            ):
                c = Character()
                c.ParseFromString(blob)
                char_levels.append(
                    {
                        "character_id": int(c.character_id),
                        "level": int(c.level),
                        "max_level": int(c.max_level),
                    }
                )
        except Exception:
            pass
        kv_ns = {}
        if "player_kv" in tables:
            for ns, n in conn.execute(
                "SELECT ns, COUNT(*) FROM player_kv WHERE player_id=? GROUP BY ns",
                (player_id,),
            ):
                kv_ns[ns] = n
        return {
            "profile": profile,
            "username": (user["username"] if user else "") or "",
            "unlock_functions": unlocks,
            "unlock_count": len(unlocks),
            "team": team,
            "table_counts": counts,
            "quest_status": quest_status,
            "characters": char_levels,
            "kv_namespaces": kv_ns,
            "db_path": str(db_path()),
            "server_running": server_may_be_running(),
        }
    finally:
        conn.close()


def _wipe_player_rows(
    conn: sqlite3.Connection, player_id: int, *, wipe_user: bool
) -> Dict[str, int]:
    """Delete every DB row tied to this player. Returns removed counts."""
    removed: Dict[str, int] = {}
    pid = int(player_id)

    # 1) Per-player tables (dynamic discovery).
    for table in _existing_player_tables(conn):
        cur = conn.execute(f"DELETE FROM {table} WHERE player_id=?", (pid,))
        if cur.rowcount:
            removed[table] = cur.rowcount

    # 2) Other columns that reference the player id.
    for table in _table_names(conn):
        if table in ("players", "users") or table.startswith("sqlite_"):
            continue
        cols = set(_table_columns(conn, table))
        for col in (
            "friend_id",
            "target_player_id",
            "liker_player_id",
            "from_player_id",
            "to_player_id",
        ):
            if col not in cols:
                continue
            cur = conn.execute(f"DELETE FROM {table} WHERE {col}=?", (pid,))
            if cur.rowcount:
                removed[f"{table}.{col}"] = cur.rowcount

    # 3) Global snapshots that embed this player.
    removed.update(_scrub_global_kv(conn, pid))

    # 4) players row
    cur = conn.execute("DELETE FROM players WHERE player_id=?", (pid,))
    if cur.rowcount:
        removed["players"] = cur.rowcount

    # 5) login account (required for a true delete; optional for reset)
    if wipe_user:
        cur = conn.execute("DELETE FROM users WHERE id=?", (pid,))
        if cur.rowcount:
            removed["users"] = cur.rowcount

    return removed


def _assert_fully_purged(
    conn: sqlite3.Connection, player_id: int, *, allow_user_row: bool
) -> None:
    leftover = _count_player_refs(conn, player_id)
    if allow_user_row:
        leftover.pop("users", None)
    if leftover:
        raise RuntimeError(
            f"player {player_id} wipe incomplete, leftover={leftover}"
        )


def delete_player(player_id: int, *, delete_user: bool = True) -> Dict[str, Any]:
    """Fully remove a player account and every related row/snapshot.

    Deletes the login ``users`` row by default so the next login with the same
    username creates a brand-new user id + fresh ``init_player`` state.
    """
    conn = _connect(readonly=False)
    try:
        exists = conn.execute(
            "SELECT 1 FROM players WHERE player_id=?", (player_id,)
        ).fetchone()
        user_exists = conn.execute(
            "SELECT 1 FROM users WHERE id=?", (player_id,)
        ).fetchone()
        if not exists and not user_exists:
            raise KeyError(f"player {player_id} not found")
        removed = _wipe_player_rows(conn, player_id, wipe_user=bool(delete_user))
        conn.commit()
        _assert_fully_purged(conn, player_id, allow_user_row=not bool(delete_user))
        return {
            "player_id": player_id,
            "removed": {k: v for k, v in removed.items() if v},
            "user_deleted": bool(removed.get("users")),
            "server_running": server_may_be_running(),
        }
    finally:
        conn.close()


def reset_player(player_id: int, *, keep_name: bool = True) -> Dict[str, Any]:
    """Wipe all progress (keep login user) and re-seed via db.init_player."""
    from utils.res_loader import init as res_init, res
    import utils.db as db
    import secrets

    if not res:
        res_init()

    path = db_path()
    conn = _connect(readonly=False)
    try:
        row = conn.execute(
            "SELECT player_name FROM players WHERE player_id=?", (player_id,)
        ).fetchone()
        user = conn.execute(
            "SELECT username FROM users WHERE id=?", (player_id,)
        ).fetchone()
        if not row and not user:
            raise KeyError(f"player {player_id} not found")
        saved_name = (row["player_name"] if row else "") or ""
        # Prefer login username when restoring a display name.
        if keep_name and not saved_name and user:
            saved_name = user["username"] or ""
        removed = _wipe_player_rows(conn, player_id, wipe_user=False)
        # Invalidate any cached client session token for this account.
        if user:
            conn.execute(
                "UPDATE users SET user_token=? WHERE id=?",
                (secrets.token_hex(16), player_id),
            )
            removed["user_token_rotated"] = 1
        conn.commit()
        _assert_fully_purged(conn, player_id, allow_user_row=True)
    finally:
        conn.close()

    # Temporarily point Config + db module at disk for init_player.
    prev_in_memory = Config.IN_MEMORY
    prev_db = db.db
    prev_conn = db.conn
    try:
        Config.IN_MEMORY = False
        disk = sqlite3.connect(str(path), check_same_thread=False)
        db.conn = disk
        db.db = db.db_warp(disk)
        # Ensure no stale players row blocks INSERT OR IGNORE.
        disk.execute("DELETE FROM players WHERE player_id=?", (player_id,))
        disk.commit()
        db.init_player(player_id)
        if keep_name and saved_name:
            disk.execute(
                "UPDATE players SET player_name=? WHERE player_id=?",
                (saved_name, player_id),
            )
        disk.commit()
    finally:
        try:
            if db.conn is not None:
                db.conn.close()
        except Exception:
            pass
        Config.IN_MEMORY = prev_in_memory
        db.db = prev_db
        db.conn = prev_conn

    return {
        "player_id": player_id,
        "kept_name": saved_name if keep_name else "",
        "removed": {k: v for k, v in removed.items() if v},
        "server_running": server_may_be_running(),
    }


def export_player(
    player_id: int,
    dest: Path,
    *,
    include_blobs: bool = False,
) -> Dict[str, Any]:
    """Export one player to JSON (summary) or a mini SQLite file (.db/.sqlite)."""
    dest = Path(dest)
    detail = player_detail(player_id)
    if dest.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
        return _export_sqlite(player_id, dest, detail)
    # JSON summary (+ optional base64 blobs)
    clean_profile = {
        k: v
        for k, v in detail["profile"].items()
        if not isinstance(v, (bytes, bytearray, memoryview))
    }
    payload: Dict[str, Any] = {
        "exported_at": datetime.now(tz=timezone.utc).isoformat(),
        "source_db": str(db_path()),
        "detail": {
            **{k: v for k, v in detail.items() if k != "profile"},
            "profile": clean_profile,
        },
    }
    if include_blobs:
        conn = _connect(readonly=True)
        try:
            blobs: Dict[str, Any] = {}
            import base64

            for table in _existing_player_tables(conn):
                cols = [d[1] for d in conn.execute(f"PRAGMA table_info({table})")]
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE player_id=?", (player_id,)
                ).fetchall()
                encoded = []
                for r in rows:
                    item = {}
                    for c in cols:
                        val = r[c]
                        if isinstance(val, (bytes, bytearray, memoryview)):
                            item[c] = {
                                "_b64": base64.b64encode(bytes(val)).decode("ascii")
                            }
                        else:
                            item[c] = val
                    encoded.append(item)
                blobs[table] = encoded
            payload["tables"] = blobs
        finally:
            conn.close()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "player_id": player_id,
        "path": str(dest),
        "format": "json",
        "bytes": dest.stat().st_size,
    }


def _export_sqlite(player_id: int, dest: Path, detail: Dict[str, Any]) -> Dict[str, Any]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    src = _connect(readonly=True)
    out = sqlite3.connect(str(dest))
    try:
        src.execute("ATTACH DATABASE ? AS exp", (str(dest),))
        # Copy schema for players + related tables, then rows.
        tables = ["players", "users"] + _existing_player_tables(src)
        for table in tables:
            create = src.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not create or not create[0]:
                continue
            out.execute(create[0])
        out.commit()
        # players / users
        cols = [d[1] for d in src.execute("PRAGMA table_info(players)")]
        row = src.execute(
            "SELECT * FROM players WHERE player_id=?", (player_id,)
        ).fetchone()
        if row:
            placeholders = ",".join("?" * len(cols))
            out.execute(
                f"INSERT INTO players ({','.join(cols)}) VALUES ({placeholders})",
                [row[c] for c in cols],
            )
        user = src.execute("SELECT * FROM users WHERE id=?", (player_id,)).fetchone()
        if user:
            ucols = [d[1] for d in src.execute("PRAGMA table_info(users)")]
            out.execute(
                f"INSERT INTO users ({','.join(ucols)}) VALUES ({','.join('?'*len(ucols))})",
                [user[c] for c in ucols],
            )
        for table in _existing_player_tables(src):
            cols = [d[1] for d in src.execute(f"PRAGMA table_info({table})")]
            rows = src.execute(
                f"SELECT * FROM {table} WHERE player_id=?", (player_id,)
            ).fetchall()
            if not rows:
                continue
            placeholders = ",".join("?" * len(cols))
            out.executemany(
                f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})",
                [[r[c] for c in cols] for r in rows],
            )
        out.commit()
        meta = {
            "player_id": player_id,
            "exported_at": datetime.now(tz=timezone.utc).isoformat(),
            "summary": {
                "name": detail.get("profile", {}).get("player_name"),
                "level": detail.get("profile", {}).get("level"),
                "unlock_count": detail.get("unlock_count"),
                "table_counts": detail.get("table_counts"),
            },
        }
        out.execute("CREATE TABLE IF NOT EXISTS export_meta (k TEXT PRIMARY KEY, v TEXT)")
        out.execute(
            "INSERT OR REPLACE INTO export_meta(k,v) VALUES('json',?)",
            (json.dumps(meta, ensure_ascii=False),),
        )
        out.commit()
    finally:
        try:
            src.execute("DETACH DATABASE exp")
        except Exception:
            pass
        src.close()
        out.close()
    return {
        "player_id": player_id,
        "path": str(dest),
        "format": "sqlite",
        "bytes": dest.stat().st_size,
    }


def backup_database(dest: Optional[Path] = None) -> Dict[str, Any]:
    src = db_path()
    if dest is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = src.with_name(f"player.backup_{stamp}.db")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return {"source": str(src), "path": str(dest), "bytes": dest.stat().st_size}


def clear_unlock_function(player_id: int, function_id: int) -> Dict[str, Any]:
    conn = _connect(readonly=False)
    try:
        row = conn.execute(
            "SELECT unlock_functions FROM players WHERE player_id=?", (player_id,)
        ).fetchone()
        if not row:
            raise KeyError(f"player {player_id} not found")
        unlocks = list(pickle.loads(row[0]) or []) if row[0] else []
        before = len(unlocks)
        unlocks = [u for u in unlocks if int(u) != int(function_id)]
        conn.execute(
            "UPDATE players SET unlock_functions=? WHERE player_id=?",
            (pickle.dumps(unlocks), player_id),
        )
        conn.execute(
            "DELETE FROM player_kv WHERE player_id=? AND ns='unlock_tip' AND k=?",
            (player_id, str(function_id)),
        )
        conn.commit()
        return {
            "player_id": player_id,
            "function_id": function_id,
            "before": before,
            "after": len(unlocks),
            "removed": before - len(unlocks),
        }
    finally:
        conn.close()


def set_player_level(
    player_id: int, level: int, *, world_level: Optional[int] = None, exp: int = 0
) -> Dict[str, Any]:
    conn = _connect(readonly=False)
    try:
        exists = conn.execute(
            "SELECT 1 FROM players WHERE player_id=?", (player_id,)
        ).fetchone()
        if not exists:
            raise KeyError(f"player {player_id} not found")
        if world_level is None:
            conn.execute(
                "UPDATE players SET level=?, exp=? WHERE player_id=?",
                (int(level), int(exp), player_id),
            )
        else:
            conn.execute(
                "UPDATE players SET level=?, exp=?, world_level=? WHERE player_id=?",
                (int(level), int(exp), int(world_level), player_id),
            )
        conn.commit()
        return {
            "player_id": player_id,
            "level": int(level),
            "exp": int(exp),
            "world_level": world_level,
        }
    finally:
        conn.close()


def rename_player(player_id: int, name: str) -> Dict[str, Any]:
    conn = _connect(readonly=False)
    try:
        cur = conn.execute(
            "UPDATE players SET player_name=? WHERE player_id=?",
            (name, player_id),
        )
        if cur.rowcount == 0:
            raise KeyError(f"player {player_id} not found")
        conn.commit()
        return {"player_id": player_id, "player_name": name}
    finally:
        conn.close()
