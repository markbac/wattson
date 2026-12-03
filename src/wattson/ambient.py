"""Conditions outside the house at any moment: temperature, light and whether it is dark."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo

from . import sun
from .tempest import Weather


@dataclass
class Ambient:
    tz: tzinfo
    latitude: float | None = None
    longitude: float | None = None
    weather: Weather | None = None
    heating_base_c: float = 15.5
    _sun: dict[date, tuple[datetime | None, datetime | None, float]] = field(default_factory=dict, repr=False)

    @property
    def located(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    def temp(self, t: datetime) -> float | None:
        return self.weather.temp(t) if self.weather else None

    def lux(self, t: datetime) -> float | None:
        return self.weather.lux(t) if self.weather else None

    def dark(self, t: datetime) -> bool | None:
        return sun.is_dark(t, self.latitude, self.longitude) if self.located else None

    def sun_times(self, d: date) -> tuple[datetime | None, datetime | None, float] | None:
        """Sunrise, sunset and daylight hours on local date ``d``."""
        if not self.located:
            return None
        if d not in self._sun:
            rise, set_ = sun.sun_times(d, self.latitude, self.longitude, self.tz)
            self._sun = {d: (rise, set_, sun.daylight_hours(d, self.latitude, self.longitude, self.tz))}
        return self._sun[d]
