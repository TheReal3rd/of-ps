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
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from config import Config

logger = logging.getLogger(__name__)

_SESSION_TTL = 12 * 3600
_sessions: dict[str, dict] = {}
_session_lock = threading.Lock()
_schedule_lock = threading.Lock()
_server: ThreadingHTTPServer | None = None
_started = False
_stop = threading.Event()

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
    ran = 0
    with _schedule_lock:
        jobs = _load_jobs()
        changed = False
        for job in jobs:
            if not _job_due(job, now):
                continue
            command = str(job.get("command") or "").strip()
            job["last_run"] = now
            if int(job.get("every_sec") or 0) <= 0:
                job["enabled"] = False
            changed = True
            ran += 1
            if not command:
                job["last_result"] = "Empty command."
                continue
            try:
                job["last_result"] = (cmd.run_command(command) or "OK.")[:800]
            except Exception as exc:
                logger.exception("scheduled command failed")
                job["last_result"] = f"Error: {exc}"[:800]
        if changed:
            _save_jobs(jobs)
    return ran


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
body.panel {{ display:grid; grid-template-columns:minmax(300px, 32vw) minmax(0, 1fr); height:100vh; }}
aside, main {{ min-height:0; overflow:auto; }}
aside {{ border-right:1px solid #2c3944; padding:12px; background:#161d24; }}
main {{ padding:12px 16px 20px; display:grid; grid-template-columns:1fr 1fr; gap:12px; align-content:start; }}
h1 {{ font-size:18px; margin:0; }}
h2 {{ font-size:15px; margin:0 0 8px; }}
.top {{ display:flex; justify-content:space-between; align-items:center; gap:12px; margin-bottom:8px; }}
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
.settings {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(260px, 1fr)); gap:10px; }}
.setting {{ background:#12181e; border:1px solid #2c3944; border-radius:8px; padding:8px; }}
.setting .check {{ display:flex; align-items:center; gap:8px; }}
.setting .check input {{ width:auto; }}
.small {{ color:#8ea0ad; font-size:12px; margin:4px 0 0; }}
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
    from utils import config_flags

    flags = config_flags.read_flags()
    groups: dict[str, list[str]] = {}
    for name, (scope, desc) in config_flags.MANAGED_FLAGS.items():
        value = flags.get(name)
        groups.setdefault(scope, []).append(_setting_field(name, desc, value))
    blocks = []
    for scope, fields in groups.items():
        blocks.append(f"<h3>{html.escape(scope)}</h3>" + "".join(fields))
    return f"""
<form class="span2" method="post" action="/config">
<h2>Server configuration</h2>
<p class="small">Port binds and TLS apply after a restart. Other options apply on the next request.</p>
<input type="hidden" name="csrf" value="{html.escape(csrf)}">
{''.join(blocks)}
<button type="submit">Save configuration</button>
</form>
"""


def _setting_field(name: str, desc: str, value) -> str:
    label = html.escape(name)
    hint = html.escape(desc)
    if isinstance(value, bool):
        checked = " checked" if value else ""
        return (
            f"<div class='setting'><label>{label}</label>"
            f"<input type='hidden' name='{label}' value='0'>"
            f"<label class='check'><input type='checkbox' name='{label}' value='1'{checked}> On</label>"
            f"<p class='small'>{hint}</p></div>"
        )
    if isinstance(value, int):
        return (
            f"<div class='setting'><label for='cfg-{label}'>{label}</label>"
            f"<input id='cfg-{label}' name='{label}' type='number' value='{int(value)}'>"
            f"<p class='small'>{hint}</p></div>"
        )
    if name == "CENSORSHIP_MODE":
        current = str(value or "block")
        options = "".join(
            f"<option value='{mode}'{' selected' if current == mode else ''}>{mode}</option>"
            for mode in ("block", "replace")
        )
        return (
            f"<div class='setting'><label for='cfg-{label}'>{label}</label>"
            f"<select id='cfg-{label}' name='{label}'>{options}</select>"
            f"<p class='small'>{hint}</p></div>"
        )
    secret = name in ("EMAIL_LOGIN_SMTP_PASSWORD", "DISCORD_REPORT_WEBHOOK_URL")
    shown = "" if secret else html.escape(str(value or ""))
    kind = "password" if secret else "text"
    placeholder = "Leave blank to keep the current value" if secret else ""
    return (
        f"<div class='setting'><label for='cfg-{label}'>{label}</label>"
        f"<input id='cfg-{label}' name='{label}' type='{kind}' value='{shown}' placeholder='{placeholder}'>"
        f"<p class='small'>{hint}</p></div>"
    )


def _save_settings(form: dict[str, str]) -> str:
    from utils import config_flags

    current = config_flags.read_flags()
    changed: list[str] = []
    for name in config_flags.MANAGED_FLAGS:
        if name not in current:
            continue
        old = current[name]
        if isinstance(old, bool):
            new = str(form.get(name) or "0") == "1"
        elif isinstance(old, int):
            try:
                new = int(str(form.get(name) or "").strip())
            except ValueError:
                return f"{name} must be a number."
        else:
            raw = str(form.get(name) if form.get(name) is not None else "")
            if name in ("EMAIL_LOGIN_SMTP_PASSWORD", "DISCORD_REPORT_WEBHOOK_URL") and not raw.strip():
                continue
            new = raw.strip() if name != "EMAIL_LOGIN_SMTP_PASSWORD" else raw
        if new == old:
            continue
        try:
            config_flags.write_flag(name, new)
        except Exception as exc:
            return f"Could not save {name}: {exc}"
        changed.append(name)
    if not changed:
        return "No configuration changes."
    return "Saved " + ", ".join(changed) + "."


def _panel_page(session: dict, flash: str = "") -> bytes:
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
    body = f"""
<aside>
<div class="top"><h1>Players</h1><span>{len(players)} online</span></div>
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
<input type="hidden" name="command" value="save">
<button type="submit">Save database</button>
</form>
<form id="player-form" method="post" action="/player" hidden>
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="player_id" id="player-form-id">
<input type="hidden" name="action" id="player-form-action">
<input type="hidden" name="duration" id="player-form-duration">
<input type="hidden" name="reason" id="player-form-reason">
</form>
</aside>
<main>
<div class="top span2"><h1>{html.escape(user['username'])}</h1>
<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf}"><button class="quiet" type="submit">Sign out</button></form>
</div>
{note}
<form method="post" action="/announce">
<h2>Announcement</h2>
<input type="hidden" name="csrf" value="{csrf}">
<textarea name="message" rows="4" required></textarea>
<label><input type="checkbox" name="fireworks" value="1" style="width:auto"> Fireworks</label>
<button type="submit">Send</button>
</form>
<form method="post" action="/command">
<h2>Command</h2>
<input type="hidden" name="csrf" value="{csrf}">
<input name="command" placeholder="players" required>
<button type="submit">Run</button>
</form>
<form class="span2" method="post" action="/mail" id="mail-form">
<h2>Mail</h2>
<input type="hidden" name="csrf" value="{csrf}">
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
{_settings_html(session["csrf"])}
<form method="post" action="/schedule">
<h2>Schedule</h2>
<input type="hidden" name="csrf" value="{csrf}">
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
</main>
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
}});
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


class _Handler(BaseHTTPRequestHandler):
    server_version = "of-admin"

    def log_message(self, fmt: str, *args) -> None:
        logger.debug("admin panel " + fmt, *args)

    def _send(self, status: int, body: bytes, content_type: str, extra: list[tuple[str, str]] | None = None) -> None:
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
        self.send_response(303)
        self.send_header("Location", location)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cookie_header(self) -> str:
        return self.headers.get("Cookie", "")

    def _read_form(self) -> dict[str, str]:
        length = int(self.headers.get("Content-Length") or "0")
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
        self._send(200, _panel_page(session, flash), "text/html; charset=utf-8")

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
        if path == "/config":
            return _save_settings(form)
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
    every_min = int(form.get("every_min") or "0")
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


def status_line() -> str:
    host = str(getattr(Config, "ADMIN_PANEL_HOST", "0.0.0.0") or "0.0.0.0")
    port = int(getattr(Config, "ADMIN_PANEL_PORT", 21110) or 21110)
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    state = "up" if _started else "not started"
    return (
        f"Admin panel {state}: http://{shown}:{port}\n"
        f"Separate from game HTTP {Config.HTTP_PORT} and game TCP {Config.GAME_SERVER_PORT}."
    )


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
        server = ThreadingHTTPServer((host, port), _Handler)
    except OSError as exc:
        logger.error("Admin panel cannot listen on %s:%s: %s", host, port, exc)
        return
    _server = server
    _started = True
    threading.Thread(target=server.serve_forever, name="admin-panel", daemon=True).start()
    threading.Thread(target=_scheduler, name="admin-schedule", daemon=True).start()
    logger.info(
        "Admin panel at http://%s:%s (not the game HTTP port %s or game TCP %s)",
        host,
        port,
        Config.HTTP_PORT,
        Config.GAME_SERVER_PORT,
    )
