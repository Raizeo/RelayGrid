"""Latency summaries shared by the runners and the instrumented processes."""

from collections.abc import Sequence


def percentile(ordered: Sequence[float], percent: float) -> float:
    """Percentile of already sorted values, with linear interpolation."""
    if not ordered:
        raise ValueError("percentile needs at least one value")
    position = (len(ordered) - 1) * percent / 100
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def summarize_ms(seconds: Sequence[float]) -> dict[str, float | int] | None:
    """Count, mean, p50, p95, p99 and max in milliseconds. None without samples."""
    if not seconds:
        return None
    ordered = sorted(seconds)

    def ms(value: float) -> float:
        return round(value * 1000, 3)

    return {
        "count": len(ordered),
        "mean": ms(sum(ordered) / len(ordered)),
        "p50": ms(percentile(ordered, 50)),
        "p95": ms(percentile(ordered, 95)),
        "p99": ms(percentile(ordered, 99)),
        "max": ms(ordered[-1]),
    }
