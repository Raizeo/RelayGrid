"""Look at the queue, and release expired leases, straight from the database.

For incidents in which the API can't be used. Only ``release-expired-leases
--apply`` writes anything. Payloads, secrets and error texts are never printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from datetime import timedelta
from typing import Any, TextIO

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.settings import SettingsError

OK = 0
FAILED = 1  # argparse uses 2 for wrong arguments.
EXPIRED_FOUND = 3

MAX_LIMIT = 1000
MAX_WINDOW_HOURS = 24 * 366

SessionFactory = Callable[[], AbstractContextManager[Session]]
Report = dict[str, Any]


def _cell(value: Any) -> str:
    if value is None:
        return "-"
    # An event type comes from the sender, and could hold codes that move the cursor.
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in str(value))


def _print_columns(rows: Sequence[Sequence[Any]], out: TextIO) -> None:
    cells = [[_cell(value) for value in row] for row in rows]
    widths = [max(map(len, column_)) for column_ in zip(*cells)]
    for row in cells:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip(), file=out)


def _print_table(report: Report, out: TextIO) -> None:
    facts: list[tuple[str, Any]] = []
    lists: list[tuple[str, list[Report]]] = []
    for name, value in report.items():
        if isinstance(value, dict):
            facts += [
                (f"{name}.{key}", ", ".join(item) or None if isinstance(item, list) else item)
                for key, item in value.items()
            ]
        elif isinstance(value, list):
            lists.append((name, value))
        else:
            facts.append((name, value))
    _print_columns(facts, out)
    for name, rows in lists:
        print(f"\n{name}", file=out)
        if rows:
            _print_columns([list(rows[0]), *(list(row.values()) for row in rows)], out)
        else:
            print("none", file=out)


def limit(text: str) -> int:
    number = int(text)
    if not 1 <= number <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_LIMIT}")
    return number


def hours(text: str) -> timedelta:
    number = float(text)
    if not 0 < number <= MAX_WINDOW_HOURS:
        raise argparse.ArgumentTypeError(f"must be more than 0 and at most {MAX_WINDOW_HOURS}")
    return timedelta(hours=number)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.ops",
        description="Look at the queue, and release expired leases, straight from the database.",
        epilog="Exit codes: 0 done, 1 settings or database error, 2 wrong arguments, "
        "3 expired leases found with --fail-on-expired.",
    )
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--format", choices=("table", "json"), default="table")
    check = argparse.ArgumentParser(add_help=False)
    check.add_argument(
        "--fail-on-expired", action="store_true", help="exit with 3 if there is an expired lease"
    )
    limited = argparse.ArgumentParser(add_help=False)
    limited.add_argument(
        "--limit", type=limit, default=50, help=f"most events to handle, 1 to {MAX_LIMIT} (default 50)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    summary = commands.add_parser(
        "queue-summary", parents=[shared, check], help="count events, due work, failures and migrations"
    )
    summary.add_argument(
        "--window-hours",
        type=hours,
        default=timedelta(hours=24),
        help="how far back to count error codes (default 24)",
    )
    commands.add_parser(
        "expired-leases", parents=[shared, check, limited], help="list events that a worker never finished"
    )
    release = commands.add_parser(
        "release-expired-leases",
        parents=[shared, limited],
        help="put those events back in the queue (shows what it would do, unless --apply is given)",
    )
    release.add_argument("--apply", action="store_true", help="really change the database")
    return parser


def _run(options: argparse.Namespace, session_factory: SessionFactory | None) -> Report:
    # Imported here, because it needs valid settings. --help works without them.
    from app.ops import queue
    from app.worker import main as worker

    writes = options.command == "release-expired-leases" and options.apply
    with (session_factory or worker.SessionLocal)() as db, db.begin():
        if not writes:
            # PostgreSQL then refuses any write. SQLite has no such thing and ignores it.
            db.connection(execution_options={"postgresql_readonly": True})
        now = worker._db_now(db)
        if options.command == "queue-summary":
            return queue.queue_summary(db, now, options.window_hours)
        if options.command == "expired-leases":
            return queue.expired_leases(db, now, options.limit)
        return queue.release_expired_leases(db, now, options.limit, apply=options.apply)


def main(
    argv: Sequence[str] | None = None,
    *,
    session_factory: SessionFactory | None = None,
    out: TextIO | None = None,
) -> int:
    options = build_parser().parse_args(argv)
    out = out or sys.stdout
    try:
        report = _run(options, session_factory)
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return FAILED
    except SQLAlchemyError as exc:
        # The full text can name the host, the user and the values of a query.
        print(f"error: the database request failed ({type(exc).__name__})", file=sys.stderr)
        return FAILED
    if options.format == "json":
        print(json.dumps(report, indent=2), file=out)
    else:
        _print_table(report, out)
        if report.get("applied") is False and report["selected"]:
            print("\nNothing was changed. Add --apply to release these.", file=out)
    if getattr(options, "fail_on_expired", False) and report["expired_leases"]:
        return EXPIRED_FOUND
    return OK
