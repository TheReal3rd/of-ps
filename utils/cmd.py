from config import Config
import sys
import types
import logging
import threading
import time
import traceback
from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.shortcuts import print_formatted_text
from prompt_toolkit.application import get_app_or_none

import utils.log as log_module
import utils.cmd_exec as cmd_exec

_stop_event = threading.Event()
_prompt_thread = None
_session = None
_sigint_count = 0
_sigint_deadline = 0.0
_panel_enabled = False
_panel_mod = None


def _load_panel():
    """Import the GUI panel only when it is actually used.

    A headless dedicated server often has no tkinter. Importing it at startup
    crashed ``main.py`` before ``--no-panel`` could take effect.
    """
    global _panel_mod
    if _panel_mod is False:
        return None
    if _panel_mod is not None:
        return _panel_mod
    try:
        import utils.control_panel as panel
    except ModuleNotFoundError as exc:
        if exc.name != "tkinter":
            raise
        logging.getLogger(__name__).warning(
            "tkinter is not installed; continuing without the control panel"
        )
        _panel_mod = False
        return None
    _panel_mod = panel
    return panel

_HELP_TEXT = (
    "Commands:\n"
    "  give <me|all|player_id> <item_id|name|all> [num]\n"
    "  find <name_or_id>                  (aliases: finditem, item)\n"
    "  search <name>                      (closest spellings)\n"
    "  mail <me|all|player_id> [item [num] ...] | <title> | <message>\n"
    "  gift <player_id> <item_id|name> [num]   (player: materials/gold only)\n"
    "  announce <message>                 (aliases: banner, say)\n"
    "  firework <id> [dur_time] [start_time]\n"
    "  time <1-86400>\n"
    "  tp <me|all|player_id> <scene_id> [channel_id]\n"
    "  tpd <me|all|player_id> <dungeon_id>\n"
    "  kick <me|all|player_id>\n"
    "  ban <player_id> [duration] [reason...]\n"
    "  unban <player_id>\n"
    "  mute <player_id> [duration] [reason...]\n"
    "  unmute <player_id>\n"
    "  setrole <player_id> <mod|player>\n"
    "  setmod <player_id>\n"
    "  unsetmod <player_id>\n"
    "  role [player_id]\n"
    "  mods\n"
    "  players\n"
    "  repairminigame                     (alias: fixmg)\n"
    "  minigame                           (currently disabled)\n"
    "  link\n"
    "  save\n"
    "  panel | hidepanel\n"
    "  adminpanel                         (web panel URL, port 21110)\n"
    "  stop\n"
    "  help\n"
    "\n"
    "Mail example:\n"
    "  mail all 108 100 | Maintenance Reward | Thanks for your patience.\n"
    "Announce example:\n"
    "  announce Server maintenance begins in 10 minutes.\n"
    "Moderation example:\n"
    "  ban 1000001 2h Griefing\n"
    "  mute 1000001 30m Spam\n"
    "  setrole 1000002 mod\n"
    "\n"
    "Roles: admin > mod > player (admins in admin.json; mods via setrole)\n"
    "Duration: 30s 5m 2h 1d 1w (omit = permanent; mods need a duration to ban)\n"
    "Item names: resources/item_id_names.tsv (EN+CN)\n"
    "In-game players: /gift only (materials + gold). Mods: kick/ban/mute. "
    "Admins: full set.\n"
    "GUI: control panel on by default; use --no-panel to hide."
)


def _print_to_console(text):
    try:
        print_formatted_text(ANSI(text))
    except Exception:
        try:
            print(text)
        except Exception:
            pass


def _restore_terminal():
    try:
        app = None
        if _session is not None:
            app = getattr(_session, "app", None)
        if app is None:
            app = get_app_or_none()
        if app is not None and getattr(app, "is_running", False):
            try:
                app.exit()
            except Exception:
                pass
    except Exception:
        pass


def _handle_uncaught_main(exc_type, exc_value, exc_traceback):
    try:
        logging.error(
            "Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback)
        )
        try:
            sys.__stderr__.write("Uncaught exception in main thread:\n")
            sys.__stderr__.write(
                "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
            )
        except Exception:
            pass
    finally:
        _restore_terminal()
        _stop_event.set()


def _handle_uncaught_thread(args):
    try:
        logging.error(
            "Uncaught exception in thread %s",
            getattr(args, "thread", getattr(args, "thread_name", "<unknown>")),
            exc_info=(
                getattr(args, "exc_type", None),
                getattr(args, "exc_value", None),
                getattr(args, "exc_traceback", None),
            ),
        )
        try:
            sys.__stderr__.write(
                "Uncaught exception in thread %s:\n"
                % getattr(args, "thread", getattr(args, "thread_name", "<unknown>"))
            )
            sys.__stderr__.write(
                "".join(
                    traceback.format_exception(
                        getattr(args, "exc_type", None),
                        getattr(args, "exc_value", None),
                        getattr(args, "exc_traceback", None),
                    )
                )
            )
        except Exception:
            pass
    finally:
        _restore_terminal()
        _stop_event.set()


if hasattr(threading, "excepthook"):
    threading.excepthook = _handle_uncaught_thread
else:
    _orig_thread_run = threading.Thread.run

    def _thread_run_with_excepthook(self):
        try:
            _orig_thread_run(self)
        except Exception:
            exc_type, exc_value, exc_tb = sys.exc_info()
            args = types.SimpleNamespace(
                thread=self,
                exc_type=exc_type,
                exc_value=exc_value,
                exc_traceback=exc_tb,
            )
            try:
                _handle_uncaught_thread(args)
            except Exception:
                pass
            raise

    threading.Thread.run = _thread_run_with_excepthook


sys.excepthook = _handle_uncaught_main


def _prompt_loop():
    global _sigint_count, _sigint_deadline, _session
    session = PromptSession()
    _session = session
    try:
        with patch_stdout():
            while not _stop_event.is_set():
                try:
                    text = session.prompt("> ")
                except EOFError:
                    _stop_event.set()
                    return
                except KeyboardInterrupt:
                    now = time.time()
                    if now > _sigint_deadline:
                        _sigint_count = 0
                    if _sigint_count == 0:
                        logging.warning(
                            "Press Ctrl+C again within "
                            + str(Config.CMD_SIGINT_WINDOW)
                            + " seconds to exit"
                        )
                        _sigint_count = 1
                        _sigint_deadline = now + Config.CMD_SIGINT_WINDOW
                    else:
                        _stop_event.set()
                    continue
                cmd = text.strip()
                if cmd:
                    if cmd == "stop":
                        _stop_event.set()
                        return
                    result = run_command(cmd)
                    if result:
                        print(result)
                        continue

    finally:
        _session = None
        _restore_terminal()


def run_command(cmd: str) -> str:
    """Execute one console command (shared by terminal prompt + control panel)."""
    text = (cmd or "").strip()
    if not text:
        return "Empty command."
    low = text.lower()
    if low == "help":
        return _HELP_TEXT
    if low in ("panel", "showpanel"):
        if not _panel_enabled:
            return "Control panel disabled (started with --no-panel)."
        panel = _load_panel()
        if panel is None:
            return "Control panel unavailable (tkinter is not installed)."
        if panel.show_panel():
            return "Control panel shown."
        panel.start_control_panel(_stop_event, run_command)
        return "Control panel starting."
    if low in ("hidepanel", "hide"):
        panel = _load_panel()
        if panel is not None and panel.hide_panel():
            return "Control panel hidden."
        return "Control panel is not open."
    if low in ("adminpanel", "webpanel"):
        from utils import admin_panel

        return admin_panel.status_line()
    if low == "stop":
        _stop_event.set()
        return "Stopping."
    return cmd_exec.cmd_exec(text) or ""


def start(*, panel: bool = True, terminal: bool | None = None):
    """Start logging + optional control panel + optional terminal prompt.

    ``panel``: show the hideable GUI command panel (default True when caller
    detects a display). Use ``--no-panel`` / ``--headless`` on main.py to disable.
    ``terminal``: TTY prompt loop; defaults to stdin.isatty().
    """
    global _prompt_thread, _panel_enabled
    log_module.start(_stop_event)
    _panel_enabled = bool(panel)
    if _panel_enabled:
        panel = _load_panel()
        if panel is None:
            _panel_enabled = False
        else:
            panel.start_control_panel(_stop_event, run_command)
    if terminal is None:
        terminal = bool(getattr(sys.stdin, "isatty", lambda: False)())
    if terminal:
        _prompt_thread = threading.Thread(target=_prompt_loop, daemon=True)
        _prompt_thread.start()
    elif not _panel_enabled:
        logging.getLogger(__name__).info(
            "No TTY and no control panel — use signals or in-game /commands"
        )
    return _stop_event


def wait(timeout=None):
    return _stop_event.wait(timeout)
