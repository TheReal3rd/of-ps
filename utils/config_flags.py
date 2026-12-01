"""Read/write selected Config flags.

Most flags live in config.py. Moderation / Discord / email-login options live in
server_options.json and are routed through utils.server_options.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Dict

from utils import server_options

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.py"

# flag_name -> (scope label, short description)
MANAGED_FLAGS: Dict[str, tuple[str, str]] = {
    "TURNTABLE_EVERGREEN_ALL": (
        "Server",
        "Offer every gacha-ball (ActivityTurntable) template as an evergreen activity.",
    ),
    "BLESS_TREE_EVERGREEN_ALL": (
        "Server",
        "Widen BlessingTree schedule windows in server memory on startup.",
    ),
    "ROTA_SHOP_EVERGREEN_ALL": (
        "Server",
        "Align ROTA shop (Shop 1000 / currency 119) to Demon Fox catalog; evergreen windows.",
    ),
    "MINIGAME_EVERGREEN_ALL": (
        "Server",
        "DISABLED/TODO: seasonal restaurant minigames (Café etc.) — not working yet.",
    ),

    "GAME_HALL_AUTO_UNLOCK": (
        "Server",
        "DISABLED/TODO: auto-grant 游戏厅 unlock (tied to unfinished minigames).",
    ),
    "GACHA_SPECIAL_LEGENDARY_WEIGHT": (
        "Server",
        "Weight for legendary pulls on synthetic special character banners.",
    ),
    "GACHA_SPECIAL_LEGENDARY_PITY": (
        "Server",
        "Pity threshold for synthetic special character banners.",
    ),

    "SHOW_STAFF_ROLE_TAGS": (
        "Moderation",
        "Append staff tags to names for other players (server_options.json).",
    ),
    "STAFF_TAG_ADMIN": (
        "Moderation",
        "Admin label text (server_options.json).",
    ),
    "STAFF_TAG_MOD": (
        "Moderation",
        "Mod label text (server_options.json).",
    ),
    "DISCORD_REPORT_WEBHOOK_ENABLED": (
        "Moderation",
        "Post in-game player reports to Discord (server_options.json).",
    ),
    "DISCORD_REPORT_WEBHOOK_URL": (
        "Moderation",
        "Discord webhook URL (server_options.json).",
    ),
    "DISCORD_REPORT_WEBHOOK_USERNAME": (
        "Moderation",
        "Discord webhook bot name (server_options.json).",
    ),
    "CENSORSHIP_ENABLED": (
        "Moderation",
        "Enforce curse-word / inappropriate-language filter (server_options.json).",
    ),
    "CENSORSHIP_CHAT": (
        "Moderation",
        "Apply censorship to chat messages.",
    ),
    "CENSORSHIP_NICKNAME": (
        "Moderation",
        "Apply censorship to nicknames.",
    ),
    "CENSORSHIP_BIO": (
        "Moderation",
        "Apply censorship to bios / signatures.",
    ),
    "CENSORSHIP_MODE": (
        "Moderation",
        "block = reject (BAD_WORD); replace = mask matches with ***",
    ),
    "EMAIL_LOGIN_ENABLED": (
        "Login",
        "True = email verification to register; False = testing login (server_options.json).",
    ),
    "EMAIL_LOGIN_AUTO_CREATE": (
        "Login",
        "When email login is off: allow username+password login to create accounts. Off for shared hosts.",
    ),
    "EMAIL_LOGIN_SMTP_HOST": (
        "Login",
        "SMTP host for auth emails (e.g. smtp.gmail.com).",
    ),
    "EMAIL_LOGIN_SMTP_PORT": (
        "Login",
        "SMTP port (587 STARTTLS, or 465 SSL).",
    ),
    "EMAIL_LOGIN_SMTP_USE_TLS": (
        "Login",
        "Use STARTTLS on the SMTP connection.",
    ),
    "EMAIL_LOGIN_SMTP_USER": (
        "Login",
        "SMTP login username / mailbox address.",
    ),
    "EMAIL_LOGIN_SMTP_PASSWORD": (
        "Login",
        "SMTP password or app password.",
    ),
    "EMAIL_LOGIN_FROM_EMAIL": (
        "Login",
        "From address on auth emails (defaults to SMTP user if empty).",
    ),
    "EMAIL_LOGIN_FROM_NAME": (
        "Login",
        "From display name on auth emails.",
    ),
    "LOGIN_SSL_ENABLED": (
        "Login",
        "HTTPS for the HTTP server. Keep OFF with mitmproxy Redirect (uses localhost HTTP). ON only for direct TLS clients.",
    ),
    "LOGIN_SSL_CERT_FILE": (
        "Login",
        "TLS certificate path (relative to server root or absolute).",
    ),
    "LOGIN_SSL_KEY_FILE": (
        "Login",
        "TLS private key path (relative to server root or absolute).",
    ),
    "LOGIN_VERIFY_TOKEN": (
        "Login",
        "Require valid SDK auth tokens on login / openCenter/checkToken.",
    ),
    "LOGIN_MIN_PASSWORD_LENGTH": (
        "Login",
        "Minimum password length for register / testing create.",
    ),
    "GAME_TUNNEL_ENABLED": (
        "Tunnel",
        "On: game ports bind the WireGuard address and players use the local hop. Off: listen on all interfaces.",
    ),
    "GAME_TUNNEL_ENDPOINT": (
        "Tunnel",
        "Public hostname or IP of this dedicated server, used only in player WireGuard configs.",
    ),
    "GACHA_BALL_ROTATE": (
        "Gacha",
        "On: the server builds two gacha-ball machines for this month and the launcher downloads that pack. Off: every machine stays open.",
    ),
    "GACHA_BANNER_ROTATE": (
        "Gacha",
        "On: two different limited character banners replace the fixed event list until next month.",
    ),
}

_JSON_FLAGS = set(server_options.FLAT_KEYS)


def read_flags() -> Dict[str, Any]:
    """Parse managed flags from config.py + server_options.json."""
    src = CONFIG_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    out: Dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "Config":
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                continue
            target = stmt.targets[0]
            if not isinstance(target, ast.Name) or target.id not in MANAGED_FLAGS:
                continue
            if target.id in _JSON_FLAGS:
                continue
            out[target.id] = ast.literal_eval(stmt.value)
    out.update(server_options.as_flat())
    return out


def write_flag(name: str, value: Any) -> None:
    if name not in MANAGED_FLAGS:
        raise KeyError(name)
    if name in _JSON_FLAGS:
        server_options.set_flat(name, value)
        return
    src = CONFIG_PATH.read_text(encoding="utf-8")
    if isinstance(value, bool):
        lit = "True" if value else "False"
    elif isinstance(value, int):
        lit = str(int(value))
    elif isinstance(value, str):
        lit = repr(value)
    else:
        raise TypeError(f"unsupported flag type for {name}: {type(value)}")
    pattern = rf"^(\s*{re.escape(name)}\s*=\s*).*$"
    new_src, n = re.subn(pattern, rf"\g<1>{lit}", src, count=1, flags=re.M)
    if n != 1:
        raise RuntimeError(f"could not update {name} in config.py")
    CONFIG_PATH.write_text(new_src, encoding="utf-8")
