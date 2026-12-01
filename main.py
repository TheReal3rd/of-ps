import argparse
import atexit
import logging
import signal
import threading
import time
import os
import sys

import http_server.server as http_server
from network.game_server import GameServer
import network.remote_link as remote_link
import server.notice_sync as notice_sync
import server.photo_share as photo_share
import utils.res_loader as res_loader
import utils.cmd as cmd
import utils.db as db

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    # filename='a.log',
    # filemode='w' # a
)

logger = logging.getLogger(__name__)


_stop_once = threading.Event()


def _graceful_exit(signum, frame):
    # SIGTERM/SIGINT/SIGHUP: ask main to stop cleanly (save + join threads).
    # A watchdog forces exit if shutdown hangs.
    if _stop_once.is_set():
        return
    _stop_once.set()
    try:
        import utils.cmd as cmd

        cmd._stop_event.set()
    except Exception:
        logging.getLogger(__name__).exception("failed to signal stop_event")

    def _watchdog():
        time.sleep(20)
        try:
            db.exit()
        except Exception:
            pass
        logging.shutdown()
        os._exit(0)

    threading.Thread(target=_watchdog, name="shutdown-watchdog", daemon=True).start()


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="OverField private server (of-ps)",
    )
    panel = parser.add_mutually_exclusive_group()
    panel.add_argument(
        "--panel",
        action="store_true",
        help="Show the hideable GUI control panel (default when a display is available)",
    )
    panel.add_argument(
        "--no-panel",
        "--headless",
        action="store_true",
        dest="no_panel",
        help="Hide the control panel; terminal / in-game commands only",
    )
    return parser.parse_args(argv)


def _want_panel(args) -> bool:
    if getattr(args, "no_panel", False):
        return False
    if getattr(args, "panel", False):
        return True
    # Default: show when a graphical session exists.
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def main(argv=None):
    args = _parse_args(argv)
    use_panel = _want_panel(args)

    # Create server_options.json / admin.json with defaults before anything
    # reads them, so a fresh checkout boots without missing-config errors.
    from utils import server_options, admin as admin_cfg

    server_options.ensure_file()
    admin_cfg.ensure_file()

    from utils import debug_log

    debug_log.install()
    if debug_log.enabled():
        logger.info("Debug log file: %s", debug_log.current_path())

    from utils import game_relay, game_tunnel

    game_tunnel.apply_runtime()
    if game_tunnel.enabled():
        game_tunnel.start_enroll_listener()
    game_relay.start()

    logger.info("OverFieldPS Start")
    logger.info(
        "Control panel: %s (pass --no-panel to hide, --panel to force)",
        "on" if use_panel else "off",
    )

    # GIL
    if hasattr(sys, "_is_gil_enabled"):
        logger.info(f"GIL enabled: {sys._is_gil_enabled()}")
    else:
        logger.info(f"GIL enabled: True")

    atexit.register(db.exit)
    signal.signal(signal.SIGTERM, _graceful_exit)
    signal.signal(signal.SIGINT, _graceful_exit)
    # tmux 关闭会话/终端断开会发 SIGHUP, 同样必须落盘
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _graceful_exit)

    stop_event = cmd.start(panel=use_panel)
    res_loader.init()
    db.init()

    # 社交模块内存态持久化(照片墙/心愿单/SP密码等)
    photo_share.load()

    from utils import admin_panel

    admin_panel.start()
    from utils import gacha_ball

    gacha_ball.ensure_banner_reboot()

    http_thread = threading.Thread(target=http_server.start, daemon=True)
    http_thread.start()

    game_server = GameServer()
    game_server_thread = threading.Thread(target=game_server.start, daemon=True)
    game_server_thread.start()

    remote_link.init()

    try:
        while not stop_event.is_set():
            stop_event.wait(0.1)
    except KeyboardInterrupt:
        stop_event.set()

    game_server.stop()
    # Let notice-sync flush logout times before closing the DB.
    if not notice_sync.join_loop(timeout=15.0):
        logger.warning("notice-sync thread did not stop in time")

    try:
        photo_share.save()
    except Exception:
        logger.exception("photo_share save on shutdown failed")
    # Commit + IN_MEMORY disk snapshot, then close (also stops autosave).
    db.exit()

    from utils import admin_panel

    if admin_panel.reboot_requested():
        logger.info("Soft reboot: listeners are closing, then this process starts again")
        try:
            http_server.stop()
            http_thread.join(timeout=5)
        except Exception:
            logger.exception("HTTP server did not stop for reboot")
        try:
            admin_panel.stop()
        except Exception:
            logger.exception("admin panel did not stop for reboot")
        admin_panel.perform_soft_reboot()
    logger.info("Exited cleanly")


if __name__ == "__main__":
    main()
