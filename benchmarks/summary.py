"""Turns result files into Markdown tables for a pull request."""

from benchmarks.harness import SCHEMA_VERSION, BenchmarkError

MEBIBYTE = 1024 * 1024
# Title and path in a result.
INGESTION_COLUMNS = (
    ("Events/s", ("events_per_second",)),
    ("p50 ms", ("latency_ms", "p50")),
    ("p95 ms", ("latency_ms", "p95")),
    ("p99 ms", ("latency_ms", "p99")),
    ("Errors %", ("error_rate",)),
)
DELIVERY_COLUMNS = (
    ("Events/s", ("events_per_second",)),
    ("Events/s (first 90%)", ("events_per_second_first_90_percent",)),
    ("p50 ms", ("latency_ms", "p50")),
    ("p95 ms", ("latency_ms", "p95")),
    ("p99 ms", ("latency_ms", "p99")),
    ("Claim p95 ms", ("claim_query_ms", "with_rows", "p95")),
    ("Failed", ("events_failed",)),
    ("Retries", ("retries",)),
)
COMMON_COLUMNS = (
    ("Pool peak", ("db_pool", "peak_checked_out")),
    ("DB connections", ("db_pool", "peak_connections")),
    ("Pool wait p95 ms", ("db_pool", "checkout_wait_ms", "p95")),
    ("Peak RSS MiB", ("rss_bytes", "peak")),
)


def _value(result: dict, path: tuple[str, ...]) -> float | None:
    value = result
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    if value is None:
        return None
    if path[0] == "rss_bytes":
        return value / MEBIBYTE
    return value * 100 if path == ("error_rate",) else value


def _format(value: float | None) -> str:
    if value is None:
        return "–"
    return f"{value:,}" if isinstance(value, int) else f"{value:,.1f}"


def _compared(before: float | None, after: float | None) -> str:
    if before is None or after is None or before == after:
        return _format(after)
    change = f"{(after - before) / before:+.0%}" if before else "new"
    return f"{_format(before)} → {_format(after)} ({change})"


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = [header, ["---"] + ["---:"] * (len(header) - 1), *rows]
    return "\n".join(f"| {' | '.join(line)} |" for line in lines)


def _environment(report: dict) -> str:
    environment, postgresql = report["environment"], report["environment"]["postgresql"]
    memory = environment["memory_bytes"]
    commit = (environment["git_commit"] or "unknown")[:10]
    return ", ".join(
        (
            f"`{commit}`{' with local changes' if environment['git_dirty'] else ''}",
            f"{environment['cpu']} ({environment['logical_cpus']} logical CPUs)",
            f"{memory / 1024**3:.0f} GiB RAM" if memory else "unknown RAM",
            environment["os"],
            f"Python {environment['python']}",
            f"PostgreSQL {postgresql['server_version']}"
            f" (shared_buffers {postgresql['shared_buffers']})",
        )
    )


def _check(report: dict) -> None:
    if not isinstance(report, dict) or report.get("schema_version") != SCHEMA_VERSION:
        raise BenchmarkError("this is not a result file of this benchmark version")


def _configuration_changes(before: dict, after: dict) -> list[str]:
    old, new = before["config"], after["config"]
    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))


def to_markdown(report: dict, baseline: dict | None = None) -> str:
    """A table of one result file, or of how it differs from a baseline."""
    _check(report)
    columns = INGESTION_COLUMNS if report["benchmark"] == "ingestion" else DELIVERY_COLUMNS
    # Not everything can be measured in an API that was already running.
    columns = [
        (title, path)
        for title, path in columns + COMMON_COLUMNS
        if any(_value(result, path) is not None for result in report["results"])
    ]
    lines = [f"### {report['benchmark'].capitalize()} benchmark", ""]
    earlier = {}
    if baseline is not None:
        _check(baseline)
        if baseline["benchmark"] != report["benchmark"]:
            raise BenchmarkError("the two files are results of different benchmarks")
        earlier = {result["scenario"]: result for result in baseline["results"]}
        lines += [f"- Before: {_environment(baseline)}", f"- After: {_environment(report)}"]
        if changed := _configuration_changes(baseline, report):
            lines.append(f"- **Not the same configuration:** {', '.join(changed)}")
    else:
        lines.append(f"- {_environment(report)}")
    rows = []
    for result in report["results"]:
        name = result["scenario"]
        if not result.get("completed", True):
            name += " **(timed out)**"
        row = [name]
        for _, path in columns:
            value = _value(result, path)
            before = earlier.get(result["scenario"])
            row.append(_compared(_value(before, path), value) if before else _format(value))
        rows.append(row)
    lines += ["", _table(["Scenario", *(title for title, _ in columns)], rows), ""]
    return "\n".join(lines)
