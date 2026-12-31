"""Live timings only. Saved rows don't measure a whole trial or its transitions."""

from __future__ import annotations

from collections.abc import Callable


class Progress:
    def __init__(self, execution_id: str, clock: Callable[[], float]) -> None:
        self.execution_id = execution_id
        self.clock = clock
        self.start = self.stage_start = clock()
        self.end: float | None = None
        self.stage = "preparing"
        self.stage_index = self.stage_total = None
        self.completed = 0
        self.limit = self.discovering = False
        self.durations: list[float] = []
        self.unit_start: float | None = None
        self.pacing = False

    def enter(self, stage: str, index: int | None = None, total: int | None = None) -> None:
        if (stage, index, total) != (self.stage, self.stage_index, self.stage_total):
            self.stage, self.stage_index, self.stage_total = stage, index, total
            self.stage_start = self.clock()

    def begin(self, index: int, *, limit: bool = False, discovering: bool = False, pace: bool = False) -> None:
        # Each model, screen and fixed window starts its own sequence at 1 (0 while planning).
        if index <= 1:
            self.completed = 0
            self.durations.clear()
        self.limit, self.discovering = limit, discovering
        self.pacing = pace
        self.unit_start = self.clock() if index else None
        self.enter("preparing")

    def done(self, *, measured: bool = False) -> None:
        self.completed += 1
        if measured and self.unit_start is not None:
            seconds = self.clock() - self.unit_start
            if seconds > 0:
                self.durations.append(seconds)
        self.unit_start = None

    def finish(self, state: str) -> None:
        self.enter(state)
        self.end = self.stage_start

    def snapshot(self, total: int) -> dict:
        now = self.clock() if self.end is None else self.end
        percent = None
        if total and not self.limit and not self.discovering and (self.completed < total or self.stage == "complete"):
            percent = 100 * self.completed / total
        eta = None
        if (percent is not None and self.completed < total and self.pacing and self.unit_start is not None
                and self.durations and self.end is None and self.stage not in ("cancelling", "restoring")):
            mean = sum(self.durations) / len(self.durations)
            elapsed = now - self.unit_start
            if elapsed < mean:
                # Doesn't include the next model, full validation after a screen, or restoration.
                eta = max(1, round((mean * (total - self.completed) - elapsed) * 1000))
        return dict(execution_id=self.execution_id, elapsed_ms=round((now - self.start) * 1000),
                    stage=self.stage, stage_elapsed_ms=round((now - self.stage_start) * 1000),
                    stage_index=self.stage_index, stage_total=self.stage_total, completed=self.completed,
                    total_is_limit=self.limit, percent=percent, eta_ms=eta, eta_scope="phase" if eta else None,
                    eta_samples=len(self.durations) if eta else 0, eta_basis="current" if eta else None)
