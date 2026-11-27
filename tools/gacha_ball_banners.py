#!/usr/bin/env python3
"""List / extract / replace / clone Gashapon (gacha-ball) banners.

Examples:
  ./venv/bin/python tools/gacha_ball_banners.py list
  ./venv/bin/python tools/gacha_ball_banners.py extract 7005 -o /tmp/7005.json
  ./venv/bin/python tools/gacha_ball_banners.py replace 7005 /tmp/7005.json
  ./venv/bin/python tools/gacha_ball_banners.py clone 7005 7100 --title "Custom Ball"
  ./venv/bin/python tools/gacha_ball_banners.py offers

Extract writes a self-contained JSON (meta + pool + optional milestones).
Replace/clone patch resources/data/ActivityTurntable.json — restart the server
afterward. With Config.TURNTABLE_EVERGREEN_ALL, every template is offered.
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
from utils import gacha_ball  # noqa: E402


def cmd_list(_: argparse.Namespace) -> None:
    res_init()
    rows = gacha_ball.summarize()
    print(
        f"{'tmpl':>6} {'activity':>12} {'slots':>5} {'spec':>4} {'stock':>5}  title"
    )
    for r in rows:
        print(
            f"{r['template_id']:6d} {r['activity_id']!s:>12} {r['slots']:5d} "
            f"{r['special']:4d} {r['stock']:5d}  {r['title']}"
        )
    print(f"{len(rows)} templates in ActivityTurntable.json")


def cmd_offers(_: argparse.Namespace) -> None:
    res_init()
    from config import Config

    offers = gacha_ball.evergreen_offers()
    print(f"TURNTABLE_EVERGREEN_ALL={getattr(Config, 'TURNTABLE_EVERGREEN_ALL', False)}")
    print(f"{len(offers)} evergreen offers (one per template):")
    for aid, (kind, tmpl, start, end) in sorted(offers.items(), key=lambda x: x[1][1]):
        print(
            f"  activity={aid} template={tmpl} kind={kind} "
            f"title={gacha_ball.title_of(tmpl)!r} end={end}"
        )


def cmd_extract(args: argparse.Namespace) -> None:
    res_init()
    payload = gacha_ball.extract_banner(args.template_id)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        sys.stdout.write(text)


def cmd_replace(args: argparse.Namespace) -> None:
    banner = json.loads(Path(args.banner_json).read_text(encoding="utf-8"))
    dest = gacha_ball.replace_banner(
        args.template_id, banner, new_template_id=args.as_id
    )
    print(f"replaced template {dest} in {gacha_ball.DATA_PATH}")
    print("restart the private server to reload resources")


def cmd_clone(args: argparse.Namespace) -> None:
    res_init()
    dest = gacha_ball.clone_banner(
        args.source_id, args.new_id, title=args.title or None
    )
    print(f"cloned {args.source_id} -> {dest} in {gacha_ball.DATA_PATH}")
    if args.title:
        print(f"note: set string_activity_turntable title for {dest} separately ({args.title!r})")
    print("restart the private server; TURNTABLE_EVERGREEN_ALL will auto-offer it")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="list all templates in ActivityTurntable.json")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("offers", help="show evergreen activity offers")
    p.set_defaults(func=cmd_offers)

    p = sub.add_parser("extract", help="extract one banner to JSON")
    p.add_argument("template_id", type=int)
    p.add_argument("-o", "--output", type=str, default="")
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("replace", help="replace a banner from JSON")
    p.add_argument("template_id", type=int)
    p.add_argument("banner_json", type=str)
    p.add_argument(
        "--as-id",
        type=int,
        default=None,
        help="write as a different template id (clone-in-place)",
    )
    p.set_defaults(func=cmd_replace)

    p = sub.add_parser("clone", help="clone an existing banner to a new template id")
    p.add_argument("source_id", type=int)
    p.add_argument("new_id", type=int)
    p.add_argument("--title", type=str, default="")
    p.set_defaults(func=cmd_clone)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
