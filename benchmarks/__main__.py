"""Command line: python -m benchmarks {ingest,deliver,receiver,summary,cleanup}."""

import argparse
import asyncio
import json
import sys
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path

from psycopg import sql

from benchmarks.delivery import BACKLOG, FIXED_SETTINGS, PACED, DeliveryConfig, run_delivery
from benchmarks.harness import (
    DEFAULT_OUTPUT,
    EVENT_TYPE_PREFIX,
    BenchmarkError,
    connect,
    database_url,
    delete_events,
    leftovers,
    parse_overrides,
)
from benchmarks.ingestion import CLOSED_LOOP, OPEN_LOOP, IngestionConfig, run_ingestion
from benchmarks.receiver import ReceiverConfig, serve_forever
from benchmarks.summary import to_markdown


def positive_int(raw: str) -> int:
    if (value := int(raw)) < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def non_negative_int(raw: str) -> int:
    if (value := int(raw)) < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def positive_float(raw: str) -> float:
    if not 0 < (value := float(raw)) < float("inf"):
        raise argparse.ArgumentTypeError("must be a positive number")
    return value


def add_database_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--database-url", help="PostgreSQL to use (default: $BENCHMARK_DATABASE_URL)"
    )
    parser.add_argument(
        "--allow-remote-database",
        action="store_true",
        help="accept a database that is not on this machine",
    )


def add_run_options(parser: argparse.ArgumentParser) -> None:
    add_database_options(parser)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="result directory")
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="RelayGrid setting for the measured process, such as DB_POOL_SIZE=10",
    )


def add_receiver_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("mock receiver")
    default = ReceiverConfig()
    group.add_argument("--latency-ms", type=float, default=default.latency_ms)
    group.add_argument("--latency-jitter-ms", type=float, default=default.latency_jitter_ms)
    group.add_argument("--error-ratio", type=float, default=0.0, help="share of 503 responses")
    group.add_argument("--rate-limit-ratio", type=float, default=0.0, help="share of 429 responses")
    group.add_argument("--timeout-ratio", type=float, default=0.0, help="share without an answer")
    group.add_argument("--timeout-seconds", type=float, default=default.timeout_seconds)
    group.add_argument("--retry-after-seconds", type=int, default=default.retry_after_seconds)
    group.add_argument("--response-bytes", type=int, default=default.response_bytes)
    group.add_argument("--seed", type=int, default=default.seed)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m benchmarks", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    formatter = argparse.ArgumentDefaultsHelpFormatter

    ingest = commands.add_parser("ingest", help="measure the API", formatter_class=formatter)
    add_run_options(ingest)
    defaults = IngestionConfig()
    ingest.add_argument("--api-url", help="measure this running API instead of starting one")
    ingest.add_argument(
        "--payload-bytes", type=positive_int, nargs="+", default=list(defaults.payload_bytes)
    )
    ingest.add_argument(
        "--mode", choices=(CLOSED_LOOP, OPEN_LOOP), nargs="+", default=list(defaults.modes)
    )
    ingest.add_argument("--duration", type=positive_float, default=defaults.duration_seconds)
    ingest.add_argument("--events", type=positive_int, help="stop after this many events")
    ingest.add_argument("--connections", type=positive_int, default=defaults.connections)
    ingest.add_argument(
        "--rate", type=positive_float, default=defaults.rate, help="open-loop events per second"
    )

    deliver = commands.add_parser("deliver", help="measure the worker", formatter_class=formatter)
    add_run_options(deliver)
    defaults = DeliveryConfig()
    deliver.add_argument(
        "--concurrency", type=positive_int, nargs="+", default=list(defaults.concurrency)
    )
    deliver.add_argument(
        "--load", choices=(BACKLOG, PACED), nargs="+", default=list(defaults.loads)
    )
    deliver.add_argument("--events", type=positive_int, default=defaults.events)
    deliver.add_argument(
        "--rate", type=positive_float, default=defaults.rate, help="paced events per second"
    )
    deliver.add_argument("--payload-bytes", type=positive_int, default=defaults.payload_bytes)
    deliver.add_argument("--history-rows", type=non_negative_int, default=defaults.history_rows)
    deliver.add_argument(
        "--drain-timeout", type=positive_float, default=defaults.drain_timeout_seconds
    )
    add_receiver_options(deliver)

    receiver = commands.add_parser(
        "receiver", help="run only the mock receiver", formatter_class=formatter
    )
    receiver.add_argument("--host", default="127.0.0.1")
    receiver.add_argument("--port", type=non_negative_int, default=8099)
    add_receiver_options(receiver)

    summary = commands.add_parser("summary", help="print result files as Markdown")
    summary.add_argument("result", type=Path)
    summary.add_argument("--baseline", type=Path, help="compare with this earlier result")

    cleanup = commands.add_parser("cleanup", help="find what a killed run left behind")
    add_database_options(cleanup)
    cleanup.add_argument("--yes", action="store_true", help="remove it, and not only list it")
    return parser


def receiver_config(arguments: argparse.Namespace) -> ReceiverConfig:
    try:
        return ReceiverConfig(
            **{field.name: getattr(arguments, field.name) for field in fields(ReceiverConfig)}
        )
    except ValueError as error:
        raise BenchmarkError(str(error)) from None


def write_report(report: dict, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"{report['benchmark']}-{stamp}-{report['run_id']}.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    path.with_suffix(".md").write_text(to_markdown(report), encoding="utf-8")
    return path


def read_report(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BenchmarkError(f"cannot read {path}: {error}") from None


def finish(report: dict, arguments: argparse.Namespace) -> int:
    path = write_report(report, arguments.output)
    print(f"\n{to_markdown(report)}\nWrote {path}")
    if all(result.get("completed", True) for result in report["results"]):
        return 0
    print("Not every event was finished in time; see --drain-timeout.", file=sys.stderr)
    return 1


def ingest(arguments: argparse.Namespace) -> int:
    if arguments.api_url and arguments.set:
        raise BenchmarkError("--set has no effect on an API that is already running")
    config = IngestionConfig(
        payload_bytes=tuple(arguments.payload_bytes),
        modes=tuple(arguments.mode),
        duration_seconds=arguments.duration,
        max_events=arguments.events,
        connections=arguments.connections,
        rate=arguments.rate,
        settings=parse_overrides(arguments.set),
    )
    url = database_url(arguments.database_url, arguments.allow_remote_database)
    return finish(run_ingestion(url, config, arguments.api_url), arguments)


def deliver(arguments: argparse.Namespace) -> int:
    settings = parse_overrides(arguments.set)
    if fixed := FIXED_SETTINGS & settings.keys():
        raise BenchmarkError(f"the benchmark chooses {', '.join(sorted(fixed))} itself")
    config = DeliveryConfig(
        concurrency=tuple(arguments.concurrency),
        loads=tuple(arguments.load),
        events=arguments.events,
        rate=arguments.rate,
        payload_bytes=arguments.payload_bytes,
        history_rows=arguments.history_rows,
        drain_timeout_seconds=arguments.drain_timeout,
        receiver=receiver_config(arguments),
        settings=settings,
    )
    url = database_url(arguments.database_url, arguments.allow_remote_database)
    return finish(run_delivery(url, config), arguments)


def cleanup(arguments: argparse.Namespace) -> int:
    url = database_url(arguments.database_url, arguments.allow_remote_database)
    with connect(url) as connection:
        schemas, rows = leftovers(connection)
        print(f"Schemas: {', '.join(schemas) or 'none'}\nSynthetic events: {rows}")
        if not arguments.yes:
            if schemas or rows:
                print("Run again with --yes to remove them, when no benchmark is running.")
            return 0
        for schema in schemas:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        if rows:
            delete_events(connection, EVENT_TYPE_PREFIX)
        print("Removed.")
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    try:
        if arguments.command == "ingest":
            return ingest(arguments)
        if arguments.command == "deliver":
            return deliver(arguments)
        if arguments.command == "cleanup":
            return cleanup(arguments)
        if arguments.command == "summary":
            baseline = read_report(arguments.baseline) if arguments.baseline else None
            print(to_markdown(read_report(arguments.result), baseline))
            return 0
        asyncio.run(serve_forever(receiver_config(arguments), arguments.host, arguments.port))
    except BenchmarkError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    # Windows consoles may not know the arrows and dashes of the tables.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
