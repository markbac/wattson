"""A few messages to your phone, through Home Assistant: only things worth knowing, and never twice."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, tzinfo
from pathlib import Path
from statistics import mean

from .config import AlertConfig, Tariff
from .house import DayTemps, Insights
from .meter import MeterDay
from .tariffwatch import in_usual_hours

log = logging.getLogger(__name__)
KINDS = ("cheap", "base_load", "cold", "weekly", "price", "backup", "power")
CUT = timedelta(minutes=1)  # shorter is the UPS riding out a wobble in the mains
Send = Callable[[str, str, str], None]  # title, message, tag


class Alerts:
    """Decides whether a message may go, and remembers what was sent so restarts don't repeat it."""

    def __init__(self, cfg: AlertConfig, send: Send, path: Path, tz: tzinfo):
        self.cfg, self._send, self.path, self.tz = cfg, send, path, tz
        self._sent: dict[str, dict] = {}
        if path.exists():
            self._sent = json.loads(path.read_text(encoding="utf-8"))

    def quiet(self, now: datetime) -> bool:
        local = now.astimezone(self.tz).time()
        a, b = (time.fromisoformat(x) for x in self.cfg.quiet)
        return local >= a or local < b if a > b else a <= local < b

    def offer(
        self, kind: str, key: str, title: str, message: str, now: datetime, gap: timedelta = timedelta(0)
    ) -> bool:
        """Send, unless this was sent before, something of its kind went out within ``gap``, or it is night.
        Whatever isn't sent is offered again later, so nothing is lost by waiting."""
        last = self._sent.get(kind) or {}
        if not self.cfg.notify or kind in self.cfg.off or self.quiet(now) or last.get("key") == key:
            return False
        if last.get("at") and now - datetime.fromisoformat(last["at"]) < gap:
            return False
        try:
            self._send(title, message, f"wattson_{kind}")
        except Exception as e:  # noqa: BLE001 - try again next time
            log.warning("Could not send an alert: %s", type(e).__name__)
            return False
        self._sent[kind] = {"key": key, "at": now.isoformat()}
        self._save()
        return True

    def while_on(
        self, kind: str, on: bool, title: str, message: str, now: datetime, gap: timedelta = timedelta(0)
    ) -> bool:
        """Send once each time something starts."""
        if not on:
            self.over(kind)
            return False
        return self.offer(kind, "on", title, message, now, gap)

    def over(self, kind: str) -> None:
        """Whatever was going on has stopped, so the next time is news again."""
        if (self._sent.get(kind) or {}).get("key"):
            self._sent[kind]["key"] = None
            self._save()

    def last_key(self, kind: str) -> str | None:
        return (self._sent.get(kind) or {}).get("key")

    def memo(self, name: str) -> dict:
        """Somewhere to keep notes between polls and restarts. Save them with ``keep``."""
        return self._sent.setdefault(f"memo {name}", {})

    def keep(self) -> None:
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._sent, indent=1), encoding="utf-8")
        tmp.replace(self.path)


def _gbp(x: float) -> str:
    return f"£{x:,.0f}" if abs(x) >= 20 else f"£{x:,.2f}"


def _p(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".") + "p"


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def cheap_now(alerts: Alerts, price: Insights, tariff: Tariff, now: datetime) -> bool:
    """Cheap electricity at a time it usually isn't, with long enough left to use it."""
    state, attrs = price["cheap_now"]
    until = datetime.fromisoformat(attrs["until"]) if state == "ON" and attrs.get("until") else None
    soon = in_usual_hours(tariff, now + timedelta(hours=1), alerts.tz)  # tonight's cheap hours are about to start
    on = until is not None and until - now >= timedelta(minutes=30) and not soon
    on = on and not in_usual_hours(tariff, now, alerts.tz)
    if state == "ON" and not on:
        return False  # still cheap, just not worth a message: don't count it as having ended
    when = until.astimezone(alerts.tz).strftime("%H:%M") if until else ""
    return alerts.while_on(
        "cheap",
        on,
        "Cheap electricity now",
        f"{_p(price['price_now'][0])} until {when}, because the car is charging. A good time for the washing machine "
        "or dishwasher.",
        now,
        timedelta(hours=3),
    )


def base_load(alerts: Alerts, ins: Insights, now: datetime) -> bool:
    if "base_load_rising" not in ins:
        return False
    change, a = ins["base_load_change"]
    cost = (
        f" Left like that it costs about {_gbp(a['cost_per_year_gbp'])} a year." if a.get("cost_per_year_gbp") else ""
    )
    return alerts.while_on(
        "base_load",
        ins["base_load_rising"][0] == "ON",
        "Something may have been left on",
        f"The house has used {change} W more than usual, day and night, for most of a week.{cost}",
        now,
        timedelta(days=7),
    )


def day_costs(elec: list[MeterDay], gas: list[MeterDay]) -> dict[date, dict]:
    """Pounds spent each day both fuels are settled, standing charges included."""
    g = {d.day: d for d in gas if d.pence is not None}
    out = {}
    for e in elec:
        if e.pence is None or (gas and e.day not in g):
            continue
        ev = sum(r.ev_pence for r in e.rows)
        burnt = g[e.day].pence + g[e.day].standing if gas else 0.0
        out[e.day] = {
            "electricity": (e.pence + e.standing) / 100,
            "car": ev / 100,
            "gas": burnt / 100,
            "total": (e.pence + e.standing + burnt) / 100,
        }
    return out


def cold_spell(alerts: Alerts, ahead: list[dict], costs: dict[date, dict], temps: DayTemps, now: datetime) -> bool:
    """Two or more days together, within a week, that are much colder and dearer than lately."""
    recent = [costs[d]["total"] for d in sorted(costs)[-14:]]
    warmth = [mean(temps[d]) for d in sorted(temps)[-14:]]
    if len(recent) < 7 or len(warmth) < 7:
        return False
    usual, usual_c = mean(recent), mean(warmth)
    run: list[dict] = []
    for d in ahead[:7]:
        if d["forecast"] and d["gbp"] >= 1.2 * usual and d["temp"] <= usual_c - 2.5:
            run.append(d)
        elif len(run) >= 2:
            break
        else:
            run = []
    if len(run) < 2:
        return False
    first, last = (date.fromisoformat(run[i]["d"]) for i in (0, -1))
    extra = sum(d["gbp"] - usual for d in run)
    return alerts.offer(
        "cold",
        run[0]["d"],
        "A cold spell is coming",
        f"{_day(first)} to {_day(last)} should average {mean(d['temp'] for d in run):.0f} °C, and cost about "
        f"{_gbp(extra)} more than usual.",
        now,
        timedelta(days=6),
    )


def weekly(alerts: Alerts, costs: dict[date, dict], temps: DayTemps, now: datetime) -> bool:
    """Last week, as soon as both fuels are settled for all of it."""
    today = now.astimezone(alerts.tz).date()
    start = today - timedelta(days=today.weekday() + 7)
    week, before = ([start + timedelta(days=i - back) for i in range(7)] for back in (0, 7))
    if not all(d in costs for d in week):
        return False
    total = sum(costs[d]["total"] for d in week)
    power, gas, car = (sum(costs[d][k] for d in week) for k in ("electricity", "gas", "car"))
    text = f"Electricity {_gbp(power)}"
    text += f" (the car was {_gbp(car)} of it)" if car >= 1 else ""
    text += f" and gas {_gbp(gas)}." if gas else "."
    if all(d in costs for d in before):
        diff = total - sum(costs[d]["total"] for d in before)
        text += f" That is {_gbp(abs(diff))} {'more' if diff > 0 else 'less'} than the week before."
    if all(d in temps for d in week):
        text += f" It averaged {round(mean(mean(temps[d]) for d in week))} °C outside."
    dear = max(week, key=lambda d: costs[d]["total"])
    text += f" {dear:%A} cost the most, at {_gbp(costs[dear]['total'])}."
    return alerts.offer("weekly", start.isoformat(), f"Your energy last week: {_gbp(total)}", text, now)


def price_change(alerts: Alerts, coming: dict | None, change: dict | None, now: datetime) -> bool:
    """A new price, the day before if it is known."""
    c = coming or change
    today = now.astimezone(alerts.tz).date()
    if not c or today - date.fromisoformat(c["from"]) > timedelta(days=7):
        return False
    old, new = c["old"], c["new"]
    parts = []
    for k, name in (("full_p", "Full rate"), ("cheap_p", "Cheap rate")):
        if abs(new[k] - old[k]) >= 0.05:
            parts.append(f"{name} {_p(old[k])} to {_p(new[k])}")
    if not parts:
        return False
    when = "tomorrow" if coming else f"from {_day(date.fromisoformat(c['from']))}"
    # Keyed on the new prices, so hearing about it the day before doesn't mean hearing about it again.
    key = f"{new['full_p']:.2f}/{new['cheap_p']:.2f}"
    text = f"{' and '.join(parts)} per kWh. Wattson will use the new prices by itself."
    return alerts.offer("price", key, f"Electricity prices change {when}", text, now)


def power_cut(
    alerts: Alerts, ups: dict, changes: list[tuple[datetime, str]], runtime: list[tuple[datetime, str]], now: datetime
) -> bool:
    """The power going off and coming back, as a UPS sees it. ``changes`` are its status since the last look, such as
    "OL" on the mains or "OB DISCHRG" on battery; ``runtime`` is the seconds its battery has left."""
    m = alerts.memo(f"power {ups['status']}")
    for t, value in sorted(changes):
        flags = value.split()
        if not flags or value in ("unavailable", "unknown"):
            continue
        if "OB" in flags:
            m["since"] = m.get("since") or t.isoformat()
        elif m.get("since"):
            if t - datetime.fromisoformat(m["since"]) >= CUT:
                m["last"] = [m["since"], t.isoformat()]
            m["since"] = None
    m["checked"] = now.isoformat()
    alerts.keep()
    if m.get("since"):
        since = datetime.fromisoformat(m["since"])
        if now - since < CUT:
            return False
        text = f"The {ups['name']} has been running on its battery since {_at(since, alerts.tz, now)}."
        left = _last_number(runtime)
        if left is not None:
            text += f" At this load it can last about {max(1, round(left / 60))} more minutes."
        return alerts.offer("power", f"out {m['since']}", "Power cut", text, now)
    if m.get("last"):
        a, b = (datetime.fromisoformat(x) for x in m["last"])
        told = alerts.last_key("power") == f"out {m['last'][0]}"
        minutes = max(1, round((b - a).total_seconds() / 60))
        text = f"It was off from {_at(a, alerts.tz, now)} to {_at(b, alerts.tz, now)}, {minutes} minute"
        text += "s." if minutes != 1 else "."
        title = "The power is back" if told else "There was a power cut"
        return alerts.offer("power", f"back {m['last'][0]}", title, text, now)
    return False


def _at(t: datetime, tz: tzinfo, now: datetime) -> str:
    local = t.astimezone(tz)
    same = local.date() == now.astimezone(tz).date()
    return f"{local:%H:%M}" if same else f"{local:%H:%M} on {_day(local.date())}"


def _last_number(values: list[tuple[datetime, str]]) -> float | None:
    for _, v in sorted(values, reverse=True):
        try:
            return float(v)
        except ValueError:
            continue
    return None
