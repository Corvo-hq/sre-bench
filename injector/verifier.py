"""Read independent, completed observation buckets to verify lane behavior."""
from dataclasses import dataclass
import math
from typing import Protocol

from .control import Lane

SLOS = frozenset({"checkout", "payment", "shipping", "ledger"})


class Observer(Protocol):
    def observations(self, lane: Lane) -> list[dict]: ...


@dataclass(frozen=True)
class Window:
    start: float
    end: float
    signals: frozenset[str]
    breached: frozenset[str]
    measured: frozenset[str]
    invariants_ok: bool

    @classmethod
    def parse(cls, payload: dict, lane: Lane):
        start, end = payload["start"], payload["end"]
        if payload["lane"] != lane.name or not all(
            type(value) in (int, float) and math.isfinite(value) for value in (start, end)
        ) or end <= start or type(payload["invariants_ok"]) is not bool:
            raise ValueError("Invalid observation window")
        for field in ("signals", "breached", "measured"):
            if not isinstance(payload[field], list) or any(type(item) is not str for item in payload[field]):
                raise ValueError("Invalid observation labels")
        measured = frozenset(payload["measured"])
        breached = frozenset(payload["breached"])
        if not breached <= measured <= SLOS:
            raise ValueError("SLO measurement scope is inconsistent")
        return cls(start, end, frozenset(payload["signals"]), breached, measured, payload["invariants_ok"])


class Verifier:
    def __init__(self, observer: Observer, *, generation: str | None = None):
        self.observer = observer
        self.generation = generation

    def _windows(self, lane: Lane, since: float, now: float) -> list[Window]:
        windows = sorted(
            (Window.parse(raw, lane) for raw in self.observer.observations(lane)
             if self.generation is None or raw.get("generation") == self.generation),
            key=lambda window: window.start,
        )
        if any(left.end > right.start for left, right in zip(windows, windows[1:])):
            raise ValueError("Observation windows overlap")
        return [window for window in windows if since <= window.start and window.end <= now]

    def qualify(self, lane: Lane, mechanism: dict, since: float, now: float, *,
                consecutive: int = 1) -> float | None:
        if type(consecutive) is not int or consecutive < 1:
            raise ValueError("The required streak must contain at least one window")
        spec = mechanism["verifier"]
        signals = set(spec["signals"])
        episodes = 0
        streak = 0
        active = False
        first_breach = None
        end = None
        for window in self._windows(lane, since, now):
            if consecutive > 1 and window.end - window.start != 15:
                streak = 0
                end = None
                continue
            if spec["slo"] in window.measured and spec["slo"] not in window.breached:
                active = False
            if window.start != end:
                streak = 0
            end = window.end
            if not (spec["slo"] in window.breached and signals <= window.signals):
                streak = 0
                continue
            if streak == 0:
                episode_start = window.start
            streak += 1
            if streak == consecutive and not active:
                episodes += 1
                active = True
                if first_breach is None:
                    first_breach = episode_start
        return first_breach if episodes >= spec["minimum_episodes"] else None

    def healthy_since(self, lane: Lane, since: float, now: float, seconds: float,
                      mechanism: dict | None = None) -> float | None:
        start = None
        end = None
        signals = set(mechanism["verifier"]["signals"]) if mechanism else set()
        for window in self._windows(lane, since, now):
            healthy = (
                window.invariants_ok and window.measured == SLOS and not window.breached
                and signals.isdisjoint(window.signals)
            )
            if not healthy:
                start = end = None
                continue
            if start is None or window.start != end:
                start = window.start
            end = window.end
        if start is not None and end - start >= seconds and now - end <= 60:
            return start + seconds
        return None
