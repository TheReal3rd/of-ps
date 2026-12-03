"""Admin web panel on its own port.

Game HTTP stays on Config.HTTP_PORT and game TCP on Config.GAME_SERVER_PORT.
This panel never binds those ports. Only accounts listed as admins in
admin.json can sign in, using that account's game password.
"""
from __future__ import annotations

import html
import json
import logging
import os
import secrets
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from config import Config

logger = logging.getLogger(__name__)

_SESSION_TTL = 12 * 3600
_sessions: dict[str, dict] = {}
_session_lock = threading.Lock()
_schedule_lock = threading.Lock()
_server: ThreadingHTTPServer | None = None
_started = False
_stop = threading.Event()
_reboot = threading.Event()

# Recent process log lines for the console tab. The handler only appends;
# a full buffer drops the oldest line and never blocks the logging call.
_LOG_LIMIT = 800
_log_lock = threading.Lock()
_log_seq = 0
_logs: deque[dict] = deque()
_log_handler_installed = False

_TABS = ("players", "tools", "console", "settings")

# Fields the settings tab may write. Kinds: bool, text, int, secret.
_SETTINGS: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...] = (
    (
        "Staff",
        (
            ("SHOW_STAFF_ROLE_TAGS", "Show staff tags", "bool"),
            ("STAFF_TAG_ADMIN", "Admin tag", "text"),
            ("STAFF_TAG_MOD", "Mod tag", "text"),
        ),
    ),
    (
        "Accounts",
        (
            ("EMAIL_LOGIN_ENABLED", "Email login", "bool"),
            ("EMAIL_LOGIN_AUTO_CREATE", "Create accounts from username and password", "bool"),
            ("EMAIL_LOGIN_SMTP_HOST", "SMTP host", "text"),
            ("EMAIL_LOGIN_SMTP_PORT", "SMTP port", "int"),
            ("EMAIL_LOGIN_SMTP_USE_TLS", "SMTP TLS", "bool"),
            ("EMAIL_LOGIN_SMTP_USER", "SMTP user", "text"),
            ("EMAIL_LOGIN_SMTP_PASSWORD", "SMTP password", "secret"),
            ("EMAIL_LOGIN_FROM_EMAIL", "From email", "text"),
            ("EMAIL_LOGIN_FROM_NAME", "From name", "text"),
            ("LOGIN_VERIFY_TOKEN", "Require a login token", "bool"),
            ("LOGIN_MIN_PASSWORD_LENGTH", "Minimum password length", "int"),
            ("LOGIN_SSL_ENABLED", "HTTPS on the login port", "bool"),
        ),
    ),
    (
        "Play",
        (
            ("GACHA_BALL_ROTATE", "Two gacha balls, a new pair each month", "bool"),
            ("GACHA_BANNER_ROTATE", "Rotate character gacha banners each month", "bool"),
            ("CENSORSHIP_ENABLED", "Censorship", "bool"),
            ("CENSORSHIP_CHAT", "Filter chat", "bool"),
            ("CENSORSHIP_NICKNAME", "Filter nicknames", "bool"),
            ("CENSORSHIP_BIO", "Filter bios", "bool"),
            ("CENSORSHIP_MODE", "Censorship mode (block or replace)", "text"),
            ("DEBUG_ENABLED", "Debug log file", "bool"),
        ),
    ),
    (
        "Network",
        (
            ("GAME_TUNNEL_ENABLED", "Game tunnel", "bool"),
            ("GAME_TUNNEL_ENDPOINT", "Tunnel public endpoint", "text"),
            ("DISCORD_REPORT_WEBHOOK_ENABLED", "Discord report webhook", "bool"),
            ("DISCORD_REPORT_WEBHOOK_URL", "Discord webhook URL", "text"),
            ("DISCORD_REPORT_WEBHOOK_USERNAME", "Discord webhook name", "text"),
        ),
    ),
)

_SCHEDULE_PATH = Path(__file__).resolve().parents[1] / "data" / "admin_schedules.json"


def _schedule_path() -> Path:
    override = os.environ.get("OF_ADMIN_SCHEDULES")
    return Path(override) if override else _SCHEDULE_PATH


def _load_jobs() -> list[dict]:
    path = _schedule_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict)]


def ensure_job(job_id: str, command: str, run_at: float, enabled: bool = True) -> None:
    """Insert or update one scheduled command. Used for the monthly banner restart."""
    with _schedule_lock:
        jobs = _load_jobs()
        found = False
        for job in jobs:
            if str(job.get("id") or "") != job_id:
                continue
            job["command"] = command
            job["every_sec"] = 0
            job["run_at"] = float(run_at)
            job["enabled"] = bool(enabled)
            found = True
            break
        if not found:
            jobs.append(
                {
                    "id": job_id,
                    "command": command,
                    "every_sec": 0,
                    "run_at": float(run_at),
                    "enabled": bool(enabled),
                    "last_run": 0,
                    "last_result": "",
                }
            )
        _save_jobs(jobs)


def _save_jobs(jobs: list[dict]) -> None:
    path = _schedule_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(jobs, indent=2) + "\n", encoding="utf-8")


def _parse_when(text: str) -> float:
    raw = (text or "").strip()
    if not raw:
        return 0.0
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return 0.0


def _job_due(job: dict, now: float) -> bool:
    if not job.get("enabled", True):
        return False
    every = int(job.get("every_sec") or 0)
    last = float(job.get("last_run") or 0)
    if every > 0:
        return now - last >= every
    when = float(job.get("run_at") or 0)
    return when > 0 and now >= when and last < when


def tick_schedules(now: float | None = None) -> int:
    """Run due scheduled commands. Returns how many ran."""
    import utils.cmd as cmd

    now = time.time() if now is None else now
    # Pick due jobs and mark them run under the lock, then release it before
    # running commands. A slow command must not block panel add/delete or the
    # next tick, so command execution happens outside _schedule_lock.
    due: list[tuple[str, str]] = []
    with _schedule_lock:
        jobs = _load_jobs()
        changed = False
        for job in jobs:
            if not _job_due(job, now):
                continue
            job["last_run"] = now
            if int(job.get("every_sec") or 0) <= 0:
                job["enabled"] = False
            changed = True
            due.append((str(job.get("id") or ""), str(job.get("command") or "").strip()))
        if changed:
            _save_jobs(jobs)

    results: dict[str, str] = {}
    for job_id, command in due:
        if not command:
            results[job_id] = "Empty command."
            continue
        try:
            results[job_id] = (cmd.run_command(command) or "OK.")[:800]
        except Exception as exc:
            logger.exception("scheduled command failed")
            results[job_id] = f"Error: {exc}"[:800]

    if results:
        with _schedule_lock:
            jobs = _load_jobs()
            for job in jobs:
                jid = str(job.get("id") or "")
                if jid in results:
                    job["last_result"] = results[jid]
            _save_jobs(jobs)
    return len(due)


def _scheduler() -> None:
    while not _stop.is_set():
        try:
            tick_schedules()
        except Exception:
            logger.exception("admin schedule tick failed")
        _stop.wait(5)


def authenticate(username: str, password: str) -> dict | None:
    """Check the game password, then require an admin.json admin entry.

    Does not rotate the in-game login token.
    """
    import utils.admin as admin
    import utils.db as db
    from utils import login_security

    username = str(username or "").strip()
    password = str(password or "")
    if not username or not password or db.db is None:
        return None
    try:
        cur = db.db.execute(
            "SELECT id, password FROM users WHERE username = ?",
            (username,),
        )
        row = cur.fetchone()
    except Exception:
        logger.exception("admin panel user lookup failed")
        return None
    if not row:
        return None
    ok, _needs = login_security.verify_password(password, row[1] or "")
    if not ok:
        return None
    player_id = int(row[0])
    if admin.get_role_for_player(player_id, username=username, uuid=str(player_id)) != admin.ROLE_ADMIN:
        return None
    return {"id": player_id, "username": username}


def _new_session(user: dict) -> str:
    token = secrets.token_urlsafe(32)
    with _session_lock:
        _sessions[token] = {
            "user": user,
            "csrf": secrets.token_urlsafe(24),
            "expires": time.time() + _SESSION_TTL,
        }
    return token


def _session_from_cookie(header: str) -> dict | None:
    token = ""
    for part in (header or "").split(";"):
        part = part.strip()
        if part.startswith("of_admin="):
            token = part.split("=", 1)[1].strip()
            break
    if not token:
        return None
    with _session_lock:
        row = _sessions.get(token)
        if not row or row["expires"] < time.time():
            _sessions.pop(token, None)
            return None
        row["token"] = token
        return row


def _drop_session(token: str) -> None:
    with _session_lock:
        _sessions.pop(token, None)


class _LogFeed(logging.Handler):
    """Keep a bounded copy of log records for the console tab."""

    def emit(self, record: logging.LogRecord) -> None:
        global _log_seq
        try:
            text = self.format(record)
        except Exception:
            return
        if len(text) > 4000:
            text = text[:4000] + "…"
        with _log_lock:
            _log_seq += 1
            _logs.append(
                {
                    "n": _log_seq,
                    "level": record.levelname,
                    "text": text,
                }
            )
            while len(_logs) > _LOG_LIMIT:
                _logs.popleft()


def install_log_feed() -> None:
    """Attach the console buffer to the root logger. Safe to call twice."""
    global _log_handler_installed
    root = logging.getLogger()
    if _log_handler_installed or any(isinstance(h, _LogFeed) for h in root.handlers):
        _log_handler_installed = True
        return
    handler = _LogFeed(level=logging.INFO)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root.addHandler(handler)
    _log_handler_installed = True


def recent_logs(after: int = 0, limit: int = 200) -> dict:
    """Lines with n > after, oldest first, capped to the newest `limit`."""
    with _log_lock:
        rows = [row for row in _logs if int(row["n"]) > int(after)]
    if len(rows) > limit:
        rows = rows[-limit:]
    return {"lines": rows}


def reboot_requested() -> bool:
    return _reboot.is_set()


def request_soft_reboot() -> str:
    """Ask the main loop to save, release ports, and re-exec this process.

    The HTTP response is sent by the caller first. The stop signal is delayed
    so that response can leave before the listeners close.
    """
    if _reboot.is_set():
        return "A restart is already in progress."
    _reboot.set()

    def _go() -> None:
        time.sleep(0.4)
        logger.info("Soft reboot requested from the admin panel")
        try:
            import utils.cmd as cmd

            cmd._stop_event.set()
        except Exception:
            logger.exception("could not signal the server to stop for reboot")

    threading.Thread(target=_go, name="admin-reboot", daemon=True).start()
    return "Saving and restarting the server. This page will reconnect when it is back."


def apply_settings(form: dict) -> str:
    """Write the settings form through server_options.set_flat."""
    from utils import server_options

    current = server_options.as_flat()
    changed = 0
    errors: list[str] = []
    for _title, fields in _SETTINGS:
        for key, _label, kind in fields:
            if kind == "secret" and not str(form.get(key) or "").strip():
                continue
            raw = form.get(key, "")
            try:
                if kind == "bool":
                    value = str(raw).lower() in ("1", "true", "on", "yes")
                elif kind == "int":
                    value = int(str(raw).strip())
                else:
                    value = str(raw)
            except (TypeError, ValueError):
                errors.append(key)
                continue
            if current.get(key) == value:
                continue
            try:
                server_options.set_flat(key, value)
                current[key] = value
                changed += 1
            except Exception as exc:
                errors.append(f"{key}: {exc}")
    if errors:
        return "Saved {0} setting(s). Not applied: {1}".format(changed, ", ".join(errors))
    if changed == 0:
        return "No settings changed."
    return f"Saved {changed} setting(s). Restart to apply listen ports and HTTPS."


def perform_soft_reboot() -> None:
    """Replace this process with a new copy of the same command.

    Call only after the database has been saved and the listeners have been
    closed. os.execv keeps the process id, so a launcher waiting on this
    process keeps its handle.
    """
    argv = [sys.executable, *sys.argv]
    logger.info("Soft reboot exec: %s", " ".join(argv))
    logging.shutdown()
    os.execv(sys.executable, argv)


_ITEM_PATH = Path(__file__).resolve().parents[1] / "resources" / "item_id_names.tsv"
_item_cache: list[dict] | None = None


def item_catalog() -> list[dict]:
    """Item id and names from the stored catalog."""
    global _item_cache
    if _item_cache is not None:
        return _item_cache
    rows: list[dict] = []
    try:
        lines = _ITEM_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        _item_cache = []
        return _item_cache
    for line in lines[1:]:
        parts = line.split("\t")
        if not parts or not parts[0].strip().isdigit():
            continue
        en = parts[1].strip() if len(parts) > 1 else ""
        cn = parts[2].strip() if len(parts) > 2 else ""
        rows.append({"id": int(parts[0]), "name": en or cn or parts[0], "cn": cn})
    _item_cache = rows
    return rows


def _online_players() -> list[dict]:
    try:
        import server.scene_data as scene_data
    except Exception:
        return []
    rows = []
    for session in scene_data.get_session():
        rows.append(
            {
                "id": int(getattr(session, "player_id", 0) or 0),
                "name": str(getattr(session, "player_name", "") or ""),
                "scene": int(getattr(session, "scene_id", 0) or 0),
            }
        )
    rows.sort(key=lambda item: item["id"])
    return rows


def _page(title: str, body: str, *, wide: bool = False) -> bytes:
    shell = "panel" if wide else "login"
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
html, body {{ height:100%; margin:0; background:#12171c; color:#e7eef3; font:14px/1.4 "Segoe UI", sans-serif; }}
body.login {{ display:flex; align-items:center; justify-content:center; }}
body.login form {{ width:min(420px, calc(100% - 32px)); }}
body.panel {{ display:flex; flex-direction:column; height:100vh; }}
h1 {{ font-size:18px; margin:0; }}
h2 {{ font-size:15px; margin:0 0 8px; }}
.top {{ display:flex; align-items:center; gap:12px; padding:12px 16px; border-bottom:1px solid #2c3944; background:#161d24; }}
.top form {{ background:transparent; border:0; padding:0; }}
.tabs {{ display:flex; gap:6px; flex:1; }}
.tabs button {{ background:#3a4652; }}
.tabs button.on {{ background:#1f8a78; }}
.tab {{ display:none; flex:1; min-height:0; overflow:auto; padding:12px 16px 20px; }}
#tab-players.on, #tab-tools.on {{ display:grid; grid-template-columns:minmax(280px, 34vw) minmax(0, 1fr); gap:12px; align-content:start; }}
#tab-tools.on {{ grid-template-columns:1fr 1fr; }}
#tab-console.on, #tab-settings.on {{ display:block; }}
#console {{ height:calc(100vh - 150px); overflow:auto; white-space:pre-wrap; background:#0e1419; border:1px solid #2c3944; border-radius:8px; padding:10px; margin:0; font:12px/1.45 ui-monospace, monospace; }}
form, .card {{ background:#1c242c; border:1px solid #2c3944; border-radius:10px; padding:12px; margin:0; }}
.span2 {{ grid-column:1 / -1; }}
label {{ display:block; margin:8px 0 4px; color:#b7c6d1; }}
input, textarea, select {{ width:100%; box-sizing:border-box; background:#0e1419; color:#e7eef3; border:1px solid #3a4b59; border-radius:6px; padding:8px; }}
button {{ background:#1f8a78; color:#fff; border:0; border-radius:6px; padding:7px 12px; cursor:pointer; }}
button.quiet {{ background:#3a4652; }}
button.warn {{ background:#8a3d3d; }}
.flash {{ grid-column:1 / -1; background:#24352c; border:1px solid #3e6b52; padding:8px 12px; border-radius:8px; }}
.player {{ border:1px solid #2c3944; border-radius:8px; padding:8px; margin:0 0 8px; cursor:pointer; }}
.player.on {{ border-color:#1f8a78; background:#1a2c2a; }}
.actions {{ display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }}
.actions button {{ margin:0; }}
.catalog, .picked {{ max-height:280px; overflow:auto; border:1px solid #2c3944; border-radius:8px; }}
.catalog button, .picked button {{ width:100%; text-align:left; background:transparent; color:#e7eef3; border-radius:0; border-bottom:1px solid #24303a; }}
.catalog button:hover {{ background:#24343c; }}
.row {{ display:flex; gap:8px; }}
.row > * {{ flex:1; }}
table {{ width:100%; border-collapse:collapse; }}
td, th {{ text-align:left; padding:6px 4px; border-bottom:1px solid #2c3944; vertical-align:top; }}
code {{ word-break:break-all; }}
</style>
</head>
<body class="{shell}">{body}</body>
</html>"""
    return doc.encode("utf-8")


def _login_page(error: str = "") -> bytes:
    err = f"<p class='flash'>{html.escape(error)}</p>" if error else ""
    body = f"""
<form method="post" action="/login">
<h1>Admin</h1>
{err}
<label>Account name</label>
<input name="username" autocomplete="username" required>
<label>Password</label>
<input name="password" type="password" autocomplete="current-password" required>
<button type="submit">Sign in</button>
</form>
"""
    return _page("Admin sign in", body)


def _settings_html(csrf: str) -> str:
    from utils import server_options

    values = server_options.as_flat()
    blocks: list[str] = []
    for title, fields in _SETTINGS:
        rows: list[str] = []
        for key, label, kind in fields:
            current = values.get(key, "")
            if kind == "bool":
                checked = " checked" if current else ""
                control = (
                    f"<input type='hidden' name='{key}' value='0'>"
                    f"<label><input type='checkbox' name='{key}' value='1' "
                    f"style='width:auto'{checked}> {html.escape(label)}</label>"
                )
            elif kind == "secret":
                control = (
                    f"<label>{html.escape(label)}</label>"
                    f"<input name='{key}' type='password' autocomplete='new-password' "
                    f"placeholder='Leave blank to keep the current value'>"
                )
            elif kind == "int":
                control = (
                    f"<label>{html.escape(label)}</label>"
                    f"<input name='{key}' type='number' value='{html.escape(str(current))}'>"
                )
            else:
                control = (
                    f"<label>{html.escape(label)}</label>"
                    f"<input name='{key}' value='{html.escape(str(current))}'>"
                )
            rows.append(control)
        blocks.append(
            f"<div class='card'><h2>{html.escape(title)}</h2>{''.join(rows)}</div>"
        )
    return (
        "<form method='post' action='/settings'>"
        f"<input type='hidden' name='csrf' value='{html.escape(csrf)}'>"
        "<input type='hidden' name='tab' value='settings'>"
        "<p>Saved options are read again on the next use. Listen ports and HTTPS "
        "take effect after a restart.</p>"
        + "".join(blocks)
        + "<button type='submit'>Save settings</button></form>"
    )


def _panel_page(session: dict, flash: str = "", tab: str = "players") -> bytes:
    user = session["user"]
    csrf = html.escape(session["csrf"])
    note = f"<p class='flash'>{html.escape(flash)}</p>" if flash else ""
    players = _online_players()
    player_html = "".join(
        "<div class='player' data-id='{id}' data-name='{name}'>"
        "<strong>{name}</strong><div>{id} · scene {scene}</div></div>".format(
            id=row["id"],
            name=html.escape(row["name"] or str(row["id"])),
            scene=row["scene"],
        )
        for row in players
    ) or "<p>Nobody is online.</p>"
    jobs = _load_jobs()
    job_rows = "".join(
        "<tr><td><code>{cmd}</code></td><td>{when}</td><td>{state}</td><td>{result}</td><td>"
        "<form method='post' action='/schedule/delete' style='margin:0'>"
        "<input type='hidden' name='csrf' value='{csrf}'>"
        "<input type='hidden' name='tab' value='tools'>"
        "<input type='hidden' name='id' value='{jid}'>"
        "<button class='quiet' type='submit'>Remove</button></form></td></tr>".format(
            cmd=html.escape(str(job.get("command") or "")),
            when=html.escape(_job_when(job)),
            state="on" if job.get("enabled", True) else "done",
            result=html.escape(str(job.get("last_result") or "")),
            csrf=csrf,
            jid=html.escape(str(job.get("id") or "")),
        )
        for job in jobs
    ) or "<tr><td colspan='5'>No scheduled commands.</td></tr>"
    if tab not in _TABS:
        tab = "players"
    on = {name: " on" if name == tab else "" for name in _TABS}
    settings = _settings_html(session["csrf"])
    body = f"""
<div class="top">
<h1>{html.escape(user['username'])}</h1>
<nav class="tabs">
<button type="button" data-tab="players" class="{on['players'].strip()}">Players</button>
<button type="button" data-tab="tools" class="{on['tools'].strip()}">Tools</button>
<button type="button" data-tab="console" class="{on['console'].strip()}">Console</button>
<button type="button" data-tab="settings" class="{on['settings'].strip()}">Settings</button>
</nav>
<form method="post" action="/reboot" onsubmit="return confirm('Save and restart the server?');">
<input type="hidden" name="csrf" value="{csrf}">
<button class="warn" type="submit">Restart</button>
</form>
<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf}"><button class="quiet" type="submit">Sign out</button></form>
</div>
{note}
<section id="tab-players" class="tab{on['players']}">
<aside>
<div class="row" style="justify-content:space-between;margin-bottom:8px"><h2>Players</h2><span>{len(players)} online</span></div>
<input id="player-filter" placeholder="Filter name or id" style="margin-bottom:8px">
<div id="player-list">{player_html}</div>
<label>Selected player</label>
<input id="player-id" placeholder="Click a player or type an id">
<div class="row">
<div><label>Duration</label><input id="mod-duration" placeholder="30m, 2h, 7d"></div>
<div><label>Reason</label><input id="mod-reason" placeholder="optional"></div>
</div>
<div class="actions">
<button type="button" data-act="kick">Kick</button>
<button type="button" class="warn" data-act="ban">Ban</button>
<button type="button" class="quiet" data-act="unban">Unban</button>
<button type="button" class="warn" data-act="mute">Mute</button>
<button type="button" class="quiet" data-act="unmute">Unmute</button>
<button type="button" class="quiet" id="use-mail">Mail this player</button>
</div>
<form method="post" action="/command" style="margin-top:12px">
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="tab" value="players">
<input type="hidden" name="command" value="save">
<button type="submit">Save database</button>
</form>
<form id="player-form" method="post" action="/player" hidden>
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="tab" value="players">
<input type="hidden" name="player_id" id="player-form-id">
<input type="hidden" name="action" id="player-form-action">
<input type="hidden" name="duration" id="player-form-duration">
<input type="hidden" name="reason" id="player-form-reason">
</form>
</aside>
<div class="card">
<h2>Selected player</h2>
<p>Kick, ban, and mute use the player id on the left. Mail this player opens Tools with that id filled in.</p>
</div>
</section>
<section id="tab-tools" class="tab{on['tools']}">
<form method="post" action="/announce">
<h2>Announcement</h2>
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="tab" value="tools">
<textarea name="message" rows="4" required></textarea>
<label><input type="checkbox" name="fireworks" value="1" style="width:auto"> Fireworks</label>
<button type="submit">Send</button>
</form>
<form method="post" action="/command">
<h2>Command</h2>
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="tab" value="tools">
<input name="command" placeholder="players" required>
<button type="submit">Run</button>
</form>
<form class="span2" method="post" action="/mail" id="mail-form">
<h2>Mail</h2>
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="tab" value="tools">
<input type="hidden" name="items" id="mail-items">
<div class="row">
<div><label>Who</label><input name="target" id="mail-target" placeholder="all or a player id" required></div>
<div><label>Title</label><input name="title" required></div>
</div>
<label>Message</label><textarea name="message" rows="3" required></textarea>
<div class="row">
<div>
<label>Find an item</label>
<input id="item-search" placeholder="Name, Chinese name, or id">
<div class="row">
<div><label>Quantity</label><input id="item-qty" type="number" min="1" value="1"></div>
</div>
<div id="item-results" class="catalog"></div>
</div>
<div>
<label>Attached</label>
<div id="item-picked" class="picked"></div>
</div>
</div>
<button type="submit">Send mail</button>
</form>
<form method="post" action="/schedule">
<h2>Schedule</h2>
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="tab" value="tools">
<label>Command</label>
<input name="command" placeholder="announce Maintenance in 10 minutes." required>
<div class="row">
<div><label>Once at</label><input name="run_at" type="datetime-local"></div>
<div><label>Every minutes</label><input name="every_min" type="number" min="1" placeholder="60"></div>
</div>
<button type="submit">Schedule</button>
</form>
<div class="card">
<h2>Scheduled</h2>
<table><tr><th>Command</th><th>When</th><th></th><th>Last result</th><th></th></tr>{job_rows}</table>
</div>
</section>
<section id="tab-console" class="tab{on['console']}">
<h2>Console</h2>
<p>Live process log. New lines appear about once a second.</p>
<pre id="console"></pre>
</section>
<section id="tab-settings" class="tab{on['settings']}">
{settings}
</section>
<script>
const csrf = {json.dumps(session["csrf"])};
const players = document.querySelectorAll(".player");
const playerId = document.getElementById("player-id");
const filter = document.getElementById("player-filter");
function selectPlayer(el) {{
  players.forEach(node => node.classList.remove("on"));
  if (el) {{ el.classList.add("on"); playerId.value = el.dataset.id; }}
}}
players.forEach(el => el.addEventListener("click", () => selectPlayer(el)));
filter.addEventListener("input", () => {{
  const q = filter.value.trim().toLowerCase();
  players.forEach(el => {{
    const blob = (el.dataset.id + " " + el.dataset.name).toLowerCase();
    el.style.display = !q || blob.includes(q) ? "" : "none";
  }});
}});
document.querySelectorAll("[data-act]").forEach(btn => btn.addEventListener("click", () => {{
  const id = playerId.value.trim();
  if (!id) return;
  document.getElementById("player-form-id").value = id;
  document.getElementById("player-form-action").value = btn.dataset.act;
  document.getElementById("player-form-duration").value = document.getElementById("mod-duration").value.trim();
  document.getElementById("player-form-reason").value = document.getElementById("mod-reason").value.trim();
  document.getElementById("player-form").submit();
}}));
document.getElementById("use-mail").addEventListener("click", () => {{
  const id = playerId.value.trim();
  if (id) document.getElementById("mail-target").value = id;
  showTab("tools");
}});
function showTab(name) {{
  document.querySelectorAll(".tab").forEach(node => node.classList.toggle("on", node.id === "tab-" + name));
  document.querySelectorAll("[data-tab]").forEach(node => node.classList.toggle("on", node.dataset.tab === name));
  if (name === "console") pullLogs();
}}
document.querySelectorAll("[data-tab]").forEach(btn => btn.addEventListener("click", () => showTab(btn.dataset.tab)));
const consoleBox = document.getElementById("console");
let logAfter = 0;
let stick = true;
consoleBox.addEventListener("scroll", () => {{
  stick = consoleBox.scrollHeight - consoleBox.scrollTop - consoleBox.clientHeight < 48;
}});
function pullLogs() {{
  fetch("/api/logs?after=" + logAfter).then(r => r.json()).then(data => {{
    const lines = data.lines || [];
    if (!lines.length) return;
    const chunk = lines.map(line => line.text).join("\\n") + "\\n";
    consoleBox.textContent += chunk;
    logAfter = lines[lines.length - 1].n;
    if (stick) consoleBox.scrollTop = consoleBox.scrollHeight;
  }}).catch(() => {{}});
}}
setInterval(pullLogs, 1000);
pullLogs();
const picked = [];
const results = document.getElementById("item-results");
const pickedBox = document.getElementById("item-picked");
const search = document.getElementById("item-search");
const qty = document.getElementById("item-qty");
const itemsField = document.getElementById("mail-items");
let catalog = [];
function esc(value) {{
  return String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}}
function syncItems() {{
  itemsField.value = picked.map(row => row.id + ":" + row.num).join(" ");
  pickedBox.innerHTML = picked.map((row, index) =>
    "<button type='button' data-index='" + index + "'>" + row.id + " " + esc(row.name) + " ×" + row.num + "</button>"
  ).join("") || "<p style='padding:8px'>No items yet.</p>";
  pickedBox.querySelectorAll("button").forEach(btn => btn.addEventListener("click", () => {{
    picked.splice(Number(btn.dataset.index), 1);
    syncItems();
  }}));
}}
function showItems() {{
  const q = search.value.trim().toLowerCase();
  const hits = !q ? catalog.slice(0, 40) : catalog.filter(row =>
    String(row.id).includes(q) || row.name.toLowerCase().includes(q) || (row.cn || "").toLowerCase().includes(q)
  ).slice(0, 60);
  results.innerHTML = hits.map(row =>
    "<button type='button' data-id='" + row.id + "'>" + row.id + " " + esc(row.name) + (row.cn && row.cn !== row.name ? " · " + esc(row.cn) : "") + "</button>"
  ).join("");
  results.querySelectorAll("button").forEach(btn => btn.addEventListener("click", () => {{
    const id = Number(btn.dataset.id);
    const row = catalog.find(item => item.id === id);
    const num = Math.max(1, Number(qty.value) || 1);
    const have = picked.find(item => item.id === id);
    if (have) have.num += num;
    else picked.push({{id, name: row ? row.name : String(id), num}});
    syncItems();
  }}));
}}
search.addEventListener("input", showItems);
fetch("/api/items").then(r => r.json()).then(data => {{ catalog = data; showItems(); }}).catch(() => {{}});
syncItems();
</script>
"""
    return _page("Admin", body, wide=True)


def _job_when(job: dict) -> str:
    every = int(job.get("every_sec") or 0)
    if every > 0:
        return f"every {max(1, every // 60)} min"
    when = float(job.get("run_at") or 0)
    if when <= 0:
        return ""
    return datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M")


def _debug_http(method: str, path: str, status: int, started: float) -> None:
    try:
        from utils import debug_log

        debug_log.http_action(
            method,
            path,
            status,
            (time.perf_counter() - started) * 1000,
        )
    except Exception:
        pass


class _Handler(BaseHTTPRequestHandler):
    server_version = "of-admin"

    def log_message(self, fmt: str, *args) -> None:
        logger.debug("admin panel " + fmt, *args)

    def _send(self, status: int, body: bytes, content_type: str, extra: list[tuple[str, str]] | None = None) -> None:
        self._debug_status = status
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in extra or []:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str, cookie: str | None = None) -> None:
        self._debug_status = 303
        self.send_response(303)
        self.send_header("Location", location)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cookie_header(self) -> str:
        return self.headers.get("Cookie", "")

    def _read_form(self) -> dict[str, str]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except (TypeError, ValueError):
            return {}
        if length < 0 or length > 262144:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        parsed = parse_qs(raw, keep_blank_values=True)
        return {key: values[-1] if values else "" for key, values in parsed.items()}

    def _require(self) -> dict | None:
        session = _session_from_cookie(self._cookie_header())
        if session is None:
            self._redirect("/login")
            return None
        return session

    def _check_csrf(self, session: dict, form: dict) -> bool:
        return secrets.compare_digest(str(form.get("csrf") or ""), str(session.get("csrf") or ""))

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        started = time.perf_counter()
        try:
            self._do_GET(path)
        finally:
            _debug_http("GET", path, getattr(self, "_debug_status", 0), started)

    def _do_GET(self, path: str) -> None:
        if path == "/login":
            self._send(200, _login_page(), "text/html; charset=utf-8")
            return
        session = _session_from_cookie(self._cookie_header())
        if path == "/api/items":
            if session is None:
                self._send(401, b"[]", "application/json")
                return
            body = json.dumps(item_catalog(), ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json")
            return
        if path == "/api/logs":
            if session is None:
                self._send(401, b"{}", "application/json")
                return
            query = parse_qs(urlparse(self.path).query)
            try:
                after = int((query.get("after") or ["0"])[-1])
            except ValueError:
                after = 0
            body = json.dumps(recent_logs(after), ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json")
            return
        if path != "/":
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        session = _session_from_cookie(self._cookie_header())
        if session is None:
            self._redirect("/login")
            return
        self._send(200, _panel_page(session), "text/html; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        started = time.perf_counter()
        try:
            self._do_POST(path)
        finally:
            _debug_http("POST", path, getattr(self, "_debug_status", 0), started)

    def _do_POST(self, path: str) -> None:
        form = self._read_form()
        if path == "/login":
            self._login(form)
            return
        session = self._require()
        if session is None:
            return
        if not self._check_csrf(session, form):
            self._send(403, b"Bad form token", "text/plain; charset=utf-8")
            return
        if path == "/logout":
            _drop_session(session["token"])
            self._redirect("/login", "of_admin=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
            return
        flash = self._act(path, form)
        tab = str(form.get("tab") or "players")
        self._send(200, _panel_page(session, flash, tab), "text/html; charset=utf-8")

    def _login(self, form: dict) -> None:
        from utils import login_security

        host = self.client_address[0] if self.client_address else ""
        allowed, retry = login_security.rate_limit_ok("admin_panel", host)
        if not allowed:
            self._send(429, _login_page(f"Try again in {retry}s."), "text/html; charset=utf-8")
            return
        user = authenticate(form.get("username", ""), form.get("password", ""))
        if user is None:
            self._send(401, _login_page("Login failed."), "text/html; charset=utf-8")
            return
        token = _new_session(user)
        self._redirect(
            "/",
            f"of_admin={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={_SESSION_TTL}",
        )

    def _act(self, path: str, form: dict) -> str:
        import utils.cmd as cmd

        if path == "/announce":
            text = " ".join(str(form.get("message") or "").split())
            if not text:
                return "Announcement text is required."
            line = "announce " + ("fw:" if form.get("fireworks") else "") + text
            return cmd.run_command(line) or "Sent."
        if path == "/mail":
            target = str(form.get("target") or "").strip()
            title = str(form.get("title") or "").strip()
            message = str(form.get("message") or "").strip()
            items = " ".join(str(form.get("items") or "").split())
            if not target or not title or not message:
                return "Mail needs a recipient, title, and message."
            head = target if not items else f"{target} {items}"
            return cmd.run_command(f"mail {head} | {title} | {message}") or "Sent."
        if path == "/player":
            return _player_action(form)
        if path == "/command":
            command = str(form.get("command") or "").strip()
            if not command or len(command) > 2000:
                return "Enter one command."
            if command.startswith("/"):
                command = command[1:]
            return cmd.run_command(command) or "OK."
        if path == "/schedule":
            return _add_job(form)
        if path == "/schedule/delete":
            return _delete_job(str(form.get("id") or ""))
        if path == "/settings":
            return apply_settings(form)
        if path == "/reboot":
            return request_soft_reboot()
        return "Unknown action."


def _player_action(form: dict) -> str:
    import utils.cmd as cmd

    action = str(form.get("action") or "").strip().lower()
    try:
        player_id = int(str(form.get("player_id") or "").strip())
    except ValueError:
        return "Choose a player."
    duration = " ".join(str(form.get("duration") or "").split())
    reason = " ".join(str(form.get("reason") or "").split())
    if action == "kick":
        line = f"kick {player_id}"
    elif action == "ban":
        line = f"ban {player_id}"
        if duration:
            line += f" {duration}"
        if reason:
            line += f" {reason}"
    elif action == "unban":
        line = f"unban {player_id}"
    elif action == "mute":
        line = f"mute {player_id}"
        if duration:
            line += f" {duration}"
        if reason:
            line += f" {reason}"
    elif action == "unmute":
        line = f"unmute {player_id}"
    else:
        return "Unknown player action."
    return cmd.run_command(line) or "OK."


def _add_job(form: dict) -> str:
    command = str(form.get("command") or "").strip()
    if command.startswith("/"):
        command = command[1:]
    if not command or len(command) > 2000:
        return "Enter a command to schedule."
    try:
        every_min = int(form.get("every_min") or "0")
    except (TypeError, ValueError):
        return "Repeat interval must be a whole number of minutes."
    run_at = _parse_when(str(form.get("run_at") or ""))
    if every_min <= 0 and run_at <= 0:
        return "Pick a time or a repeat interval."
    if every_min < 0:
        return "Repeat interval must be at least 1 minute."
    job = {
        "id": secrets.token_hex(8),
        "command": command,
        "every_sec": every_min * 60 if every_min > 0 else 0,
        "run_at": run_at if every_min <= 0 else 0,
        "enabled": True,
        "last_run": 0,
        "last_result": "",
    }
    with _schedule_lock:
        jobs = _load_jobs()
        jobs.append(job)
        _save_jobs(jobs)
    return "Scheduled."


def _delete_job(job_id: str) -> str:
    with _schedule_lock:
        jobs = [job for job in _load_jobs() if str(job.get("id") or "") != job_id]
        _save_jobs(jobs)
    return "Removed."


def stop() -> None:
    """Close the admin listener so a restart can bind the port."""
    global _server, _started
    server = _server
    _server = None
    _started = False
    _stop.set()
    if server is None:
        return
    pool = getattr(server, "pool", None)
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        server.server_close()
    except Exception:
        pass


def status_line() -> str:
    host = str(getattr(Config, "ADMIN_PANEL_HOST", "0.0.0.0") or "0.0.0.0")
    port = int(getattr(Config, "ADMIN_PANEL_PORT", 21110) or 21110)
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    state = "up" if _started else "not started"
    return (
        f"Admin panel {state}: http://{shown}:{port}\n"
        f"Separate from game HTTP {Config.HTTP_PORT} and game TCP {Config.GAME_SERVER_PORT}."
    )


class _PooledAdminServer(ThreadingHTTPServer):
    """Reuse a small worker pool instead of starting a thread per request."""

    def __init__(self, server_address, request_handler) -> None:
        super().__init__(server_address, request_handler)
        workers = int(os.environ.get("OF_ADMIN_WORKERS", "16"))
        self.pool = ThreadPoolExecutor(
            max_workers=max(1, workers), thread_name_prefix="admin-http"
        )

    def process_request(self, request, client_address) -> None:
        self.pool.submit(self._finish, request, client_address)

    def _finish(self, request, client_address) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)


def start() -> None:
    """Listen on the admin port. Safe to call once after the database is up."""
    global _server, _started
    if _started:
        return
    host = str(getattr(Config, "ADMIN_PANEL_HOST", "0.0.0.0") or "0.0.0.0")
    port = int(getattr(Config, "ADMIN_PANEL_PORT", 21110) or 21110)
    if port in (
        int(getattr(Config, "HTTP_PORT", 21000) or 21000),
        int(getattr(Config, "GAME_SERVER_PORT", 11033) or 11033),
    ):
        logger.error("Admin panel port %s is a game port. Set OF_ADMIN_PORT to another port.", port)
        return
    try:
        server = _PooledAdminServer((host, port), _Handler)
    except OSError as exc:
        logger.error("Admin panel cannot listen on %s:%s: %s", host, port, exc)
        return
    _server = server
    _started = True
    install_log_feed()
    threading.Thread(target=server.serve_forever, name="admin-panel", daemon=True).start()
    threading.Thread(target=_scheduler, name="admin-schedule", daemon=True).start()
    logger.info(
        "Admin panel at http://%s:%s (not the game HTTP port %s or game TCP %s)",
        host,
        port,
        Config.HTTP_PORT,
        Config.GAME_SERVER_PORT,
    )
