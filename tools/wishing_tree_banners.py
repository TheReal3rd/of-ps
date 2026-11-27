#!/usr/bin/env python3
"""List / extract / replace / evergreen / sync Wishing Tree (祈愿树) banners.

Examples:
  ./venv/bin/python tools/wishing_tree_banners.py list
  ./venv/bin/python tools/wishing_tree_banners.py extract 101 -o /tmp/tree_101.json
  ./venv/bin/python tools/wishing_tree_banners.py replace 101 /tmp/tree_101.json
  ./venv/bin/python tools/wishing_tree_banners.py clone 101 90101
  ./venv/bin/python tools/wishing_tree_banners.py evergreen
  ./venv/bin/python tools/wishing_tree_banners.py sync-client

`evergreen` rewrites schedule windows in resources/data/BlessingTree.json.
`sync-client` pushes that JSON (evergreen) into the OverField YooAsset
BlessingTree.bytes TextAsset so the game UI lists every tree.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
__import__("os").chdir(ROOT)

from utils.res_loader import init as res_init  # noqa: E402
from utils import wishing_tree as wt  # noqa: E402


def cmd_list(_: argparse.Namespace) -> None:
    res_init()
    rows = wt.summarize()
    print(
        f"{'id':>8} {'info':>8} {'nodes':>5} {'shop':>6}  "
        f"{'open':<20} {'close':<20}"
    )
    for r in rows:
        print(
            f"{r['tree_id']:8d} {r['info_id']:8d} {r['nodes']:5d} "
            f"{str(r['shop_i_d']):>6}  "
            f"{str(r['opening_time'] or ''):<20} {str(r['closing_time'] or ''):<20}"
        )
    orphans = wt.orphan_infos()
    print(f"{len(rows)} schedules, {len(orphans)} orphan info templates {orphans[:12]}")


def cmd_extract(args: argparse.Namespace) -> None:
    payload = wt.extract_tree(args.tree_id)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        sys.stdout.write(text)


def cmd_replace(args: argparse.Namespace) -> None:
    banner = json.loads(Path(args.banner_json).read_text(encoding="utf-8"))
    dest = wt.replace_tree(args.tree_id, banner, new_tree_id=args.as_id)
    print(f"replaced tree {dest} in {wt.DATA_PATH}")
    print("run sync-client (and restart server) to push to the game client")


def cmd_clone(args: argparse.Namespace) -> None:
    dest = wt.clone_tree(args.source_id, args.new_id)
    print(f"cloned {args.source_id} -> {dest}")


def cmd_evergreen(args: argparse.Namespace) -> None:
    created = []
    if args.rebuild_orphans:
        created = wt.ensure_schedule_for_orphan_infos()
        print(f"created schedules for orphan infos: {created}")
    n = wt.persist_evergreen()
    print(f"evergreen windows set on {n} schedule rows in {wt.DATA_PATH}")


def cmd_sync_client(args: argparse.Namespace) -> None:
    if args.rebuild_orphans:
        created = wt.ensure_schedule_for_orphan_infos()
        print(f"created schedules for orphan infos: {created}")
    stats = wt.sync_client_bundle(evergreen=not args.keep_windows)
    print(
        f"synced {stats['trees']} trees / {stats['infos']} infos "
        f"({stats['bytes']} bytes) -> {stats['bundle']}"
    )
    print(f"backup: {stats['backup']}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="list wishing-tree schedules")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("extract", help="extract one tree to JSON")
    p.add_argument("tree_id", type=int)
    p.add_argument("-o", "--output", type=str, default="")
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("replace", help="replace a tree from JSON")
    p.add_argument("tree_id", type=int)
    p.add_argument("banner_json", type=str)
    p.add_argument("--as-id", type=int, default=None)
    p.set_defaults(func=cmd_replace)

    p = sub.add_parser("clone", help="clone a tree to a new id")
    p.add_argument("source_id", type=int)
    p.add_argument("new_id", type=int)
    p.set_defaults(func=cmd_clone)

    p = sub.add_parser("evergreen", help="make all server schedule windows evergreen")
    p.add_argument(
        "--rebuild-orphans",
        action="store_true",
        help="also create schedule rows for info templates that lack one",
    )
    p.set_defaults(func=cmd_evergreen)

    p = sub.add_parser(
        "sync-client",
        help="push BlessingTree.json into the OverField client YooAsset bundle",
    )
    p.add_argument(
        "--rebuild-orphans",
        action="store_true",
        help="create schedules for orphan info templates first",
    )
    p.add_argument(
        "--keep-windows",
        action="store_true",
        help="do not force evergreen windows when syncing",
    )
    p.set_defaults(func=cmd_sync_client)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
