#!/usr/bin/env python3
"""Turn the game-only tunnel on or off, and make player packs.

Other programs are not routed into the tunnel. Each client config allows only
the server's tunnel address.

  python tools/game_tunnel.py status
  python tools/game_tunnel.py endpoint 203.0.113.10
  python tools/game_tunnel.py init
  python tools/game_tunnel.py on
  python tools/game_tunnel.py add-player alice
  python tools/game_tunnel.py off
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils import game_tunnel  # noqa: E402


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Game-only split tunnel")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("init")
    sub.add_parser("on")
    sub.add_parser("off")

    endpoint = sub.add_parser("endpoint")
    endpoint.add_argument("host", help="Public hostname or IP of the dedicated server")

    add = sub.add_parser("add-player")
    add.add_argument("name")

    remove = sub.add_parser("remove-player")
    remove.add_argument("name")

    export = sub.add_parser("export")
    export.add_argument("name")

    args = parser.parse_args(argv)
    if args.cmd == "status":
        print(game_tunnel.status_text(), end="")
        return
    if args.cmd == "init":
        path = game_tunnel.init_server()
        print(f"Server tunnel config: {path}")
        return
    if args.cmd == "on":
        game_tunnel.init_server()
        game_tunnel.set_enabled(True)
        print("Game tunnel on. Restart the server after wg-quick is up.")
        print(game_tunnel.status_text(), end="")
        return
    if args.cmd == "off":
        game_tunnel.set_enabled(False)
        print("Game tunnel off. Restart the server to listen on all interfaces again.")
        return
    if args.cmd == "endpoint":
        host = game_tunnel.set_endpoint(args.host)
        print(f"Public endpoint set to {host}")
        return
    if args.cmd == "add-player":
        folder = game_tunnel.add_player(args.name)
        print(f"Player pack: {folder}")
        print("On that PC: sudo wg-quick up ./wg.conf")
        print("Then: python hop.py")
        return
    if args.cmd == "remove-player":
        game_tunnel.remove_player(args.name)
        print(f"Removed {args.name}")
        return
    if args.cmd == "export":
        folder = game_tunnel.export_player(args.name)
        print(f"Player pack: {folder}")
        return
    parser.error(f"unknown command {args.cmd}")


if __name__ == "__main__":
    main()
