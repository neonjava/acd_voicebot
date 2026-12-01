"""Per-stage latency instrumentation (bundle, retrieval, model, planner)."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

CORE_STAGES: tuple[str, ...] = ("bundle", "retrieval", "model", "planner")


@dataclass(frozen=True)
class StageSummary:
    """Latency summary in milliseconds for a single reasoning stage."""

    stage: str
    count: int
    min_ms: float
    mean_ms: float
    p50_ms: float
    p95_ms: float
    max_ms: float
    last_ms: float
    total_ms: float


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


class LatencyTracker:
    """In-memory per-stage latency recorder using ``time.perf_counter``."""

    def __init__(self) -> None:
        self._samples: dict[str, list[float]] = {}

    def record(self, stage: str, duration_ms: float) -> None:
        if not isinstance(stage, str) or not stage.strip():
            raise ValueError("stage must be a nonblank string")
        if duration_ms < 0:
            raise ValueError("duration_ms must be nonnegative")
        self._samples.setdefault(stage, []).append(float(duration_ms))

    @contextmanager
    def measure(self, stage: str) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            self.record(stage, elapsed_ms)

    def stages(self) -> tuple[str, ...]:
        return tuple(self._samples.keys())

    def summary(self) -> dict[str, StageSummary]:
        report: dict[str, StageSummary] = {}
        for stage, values in self._samples.items():
            ordered = sorted(values)
            total = sum(values)
            report[stage] = StageSummary(
                stage=stage,
                count=len(values),
                min_ms=ordered[0],
                mean_ms=total / len(values),
                p50_ms=_percentile(ordered, 0.50),
                p95_ms=_percentile(ordered, 0.95),
                max_ms=ordered[-1],
                last_ms=values[-1],
                total_ms=total,
            )
        return report

    def to_dict(self) -> dict[str, dict[str, float | int]]:
        return {
            stage: {
                "count": stats.count,
                "min_ms": round(stats.min_ms, 4),
                "mean_ms": round(stats.mean_ms, 4),
                "p50_ms": round(stats.p50_ms, 4),
                "p95_ms": round(stats.p95_ms, 4),
                "max_ms": round(stats.max_ms, 4),
                "last_ms": round(stats.last_ms, 4),
                "total_ms": round(stats.total_ms, 4),
            }
            for stage, stats in self.summary().items()
        }

    def format_report(self) -> str:
        """Render a concise multi-line report of recorded stage latencies."""
        stats_map = self.summary()
        if not stats_map:
            return "No latency samples recorded."
        lines = []
        for stage, stats in stats_map.items():
            lines.append(
                f"{stage}: count={stats.count} mean={stats.mean_ms:.3f}ms "
                f"p50={stats.p50_ms:.3f}ms p95={stats.p95_ms:.3f}ms "
                f"max={stats.max_ms:.3f}ms"
            )
        return "\n".join(lines)
