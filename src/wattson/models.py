"""Plain data types shared across the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Sample:
    """One whole-house power reading."""

    at: datetime  # timezone-aware, start of the reading interval
    watts: float


@dataclass(slots=True)
class Event:
    """A switch-on detected in the unexplained part of the signal."""

    start: datetime
    end: datetime
    watts: float  # median step above the pre-event level
    category: str | None = None
    appliance: str | None = None  # best guess, for cooking: oven, hob, oven and hob, microwave
    session: datetime | None = None  # when the cooking session this burst belongs to began

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()

    @property
    def kwh(self) -> float:
        return self.watts * self.seconds / 3.6e6


@dataclass(slots=True)
class Allocation:
    """How one sample's watts were split across categories."""

    at: datetime
    total: float
    parts: dict[str, float] = field(default_factory=dict)
