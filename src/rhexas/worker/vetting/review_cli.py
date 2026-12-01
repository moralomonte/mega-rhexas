"""``rhexas review`` — read and write person review rows in dashboard.sqlite."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rhexas.config import Config
from rhexas.worker.live import DB_NAME, _connect
from rhexas.worker.vetting.person_reviews import (
    VERDICT_KEYS,
    clear_review,
    import_rows,
    list_rows,
    load_json_file,
    migrate,
    set_review,
)


def add_subcommands(sub) -> None:
    review = sub.add_parser("review", help="Set or list local person vetting reviews")
    review_sub = review.add_subparsers(dest="review_cmd", required=True)

    set_p = review_sub.add_parser("set", help="Save a person review for one candidate")
    set_p.add_argument("--tic", type=int, required=True)
    set_p.add_argument("--sector", type=int, required=True)
    set_p.add_argument("--verdict", required=True, help=f"One of: {', '.join(sorted(VERDICT_KEYS))}")
    set_p.add_argument("--note", default="", help="Optional note")
    set_p.add_argument("--reviewer", default="", help="Who recorded this review")

    clear_p = review_sub.add_parser("clear", help="Remove the person review for one candidate")
    clear_p.add_argument("--tic", type=int, required=True)
    clear_p.add_argument("--sector", type=int, required=True)

    review_sub.add_parser("list", help="Print every person review row")

    imp = review_sub.add_parser("import", help="Load reviews from a JSON list file")
    imp.add_argument("file", help="JSON file: list of {tic, sector, verdict, note}")
    imp.add_argument("--reviewer", default="import", help="Reviewer label stored on each row")


def _open_db(cfg: Config, write: bool = True):
    from rhexas.worker.loop import cache_dir

    cache = cache_dir(cfg)
    cache.mkdir(parents=True, exist_ok=True)
    return _connect(cache / DB_NAME, write=write), cache


def run(cfg: Config, args: argparse.Namespace) -> int:
    conn, _cache = _open_db(cfg)
    try:
        migrate(conn)
        cmd = args.review_cmd
        if cmd == "set":
            try:
                set_review(
                    conn,
                    args.tic,
                    args.sector,
                    args.verdict,
                    note=args.note or "",
                    reviewer=args.reviewer or "",
                )
            except ValueError as exc:
                print(f"rhexas review set: {exc}", file=sys.stderr)
                return 2
            except LookupError as exc:
                print(f"rhexas review set: {exc}", file=sys.stderr)
                return 1
            conn.commit()
            return 0
        if cmd == "clear":
            if not clear_review(conn, args.tic, args.sector):
                print("rhexas review clear: no person review for that tic and sector", file=sys.stderr)
                return 1
            conn.commit()
            return 0
        if cmd == "list":
            rows = list_rows(conn)
            json.dump(rows, sys.stdout, indent=2)
            sys.stdout.write("\n")
            return 0
        if cmd == "import":
            path = Path(args.file)
            if not path.is_file():
                print(f"rhexas review import: file not found: {path}", file=sys.stderr)
                return 1
            try:
                items = load_json_file(path)
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                print(f"rhexas review import: {exc}", file=sys.stderr)
                return 1
            count = import_rows(conn, items, reviewer=args.reviewer or "import")
            conn.commit()
            print(f"Applied {count} person review row(s).")
            return 0
        print(f"rhexas review: unknown subcommand {cmd}", file=sys.stderr)
        return 2
    finally:
        conn.close()