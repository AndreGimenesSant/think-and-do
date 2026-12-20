"""Deterministic scripted test double (`fake:<scenario>`) — zero network, zero subprocess."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from think_and_do.grammar import NORM1000
from think_and_do.providers.base import CallTelemetry, IndexedDelta, PlanRequest

ScriptItem = str | IndexedDelta | Exception
ScenarioFn = Callable[[PlanRequest], Sequence[ScriptItem]]


class FakePlanAdapter:
    supports_images = True
    requires_key = False

    def __init__(
        self,
        model: str = "demo",
        *,
        turns: Sequence[Sequence[ScriptItem]] | None = None,
        scenario_fn: ScenarioFn | None = None,
        coordinate_space: str = NORM1000,
    ) -> None:
        self.model = model.strip() or "demo"
        self.name = f"fake:{self.model}"
        self.coordinate_space = coordinate_space
        self.telemetry = CallTelemetry()
        self._turns: list[list[ScriptItem]] = [list(t) for t in (turns or ())]
        self._scenario_fn = scenario_fn
        self.calls: list[PlanRequest] = []

    def queue_turn(self, *items: ScriptItem) -> None:
        self._turns.append(list(items))

    async def stream_plan(self, req: PlanRequest) -> AsyncIterator[str | IndexedDelta]:
        self.telemetry = CallTelemetry()
        self.calls.append(req)

        if self._scenario_fn is not None:
            items = list(self._scenario_fn(req))
        elif self._turns:
            items = self._turns.pop(0)
        elif self.model == "ping":
            items = ["ok"]
        else:
            items = ['done "Fake task completed"']

        for item in items:
            if isinstance(item, Exception):
                raise item
            self.telemetry.on_first_chunk()
            yield item

        self.telemetry.prompt_tokens = 10
        self.telemetry.completion_tokens = 5
        self.telemetry.on_finish()


def create(model: str, config: Any = None) -> FakePlanAdapter:
    del config
    return FakePlanAdapter(model)


__all__ = ["FakePlanAdapter", "create"]
