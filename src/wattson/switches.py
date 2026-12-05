"""Lights and other switched loads seen in Home Assistant.

Each light's wattage is learned from the meter. Whenever lights switch, alone or several at once
(a scene at sunset), the whole-house reading steps by the sum of their wattages. Every such step is
one equation; a least-squares fit over many of them gives each light's share. Lights that only ever
switch together share their step equally; any time one switches alone or in a different set, the fit
can tell them apart. While a light is on, its wattage is taken out of the signal and assigned to its
category.
"""

from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from statistics import median

from .models import Sample

KEEP = 500  # switchings remembered
MIN_STEPS = 4  # switchings an entity must be part of before its estimate is trusted
GROUP_GAP = timedelta(seconds=30)  # changes this close together form one switching
MAX_SPAN = timedelta(minutes=2)  # longer runs of changes can't be measured cleanly
QUIET = timedelta(seconds=60)  # no tracked switch may change this close before or after a switching
SIDE = (timedelta(seconds=10), timedelta(seconds=40))  # readings used either side of a switching
PLUG_SIDE = (timedelta(seconds=15), timedelta(seconds=75))  # a smart plug reports less often than the meter
BRIDGE = timedelta(minutes=15)  # a light unavailable for less than this, and on both sides, stayed on
RIDGE = 1e-3  # keeps the fit solvable, and splits a step evenly between lights that always switch together

Changes = list[tuple[datetime, bool | None]]  # None while the entity is unavailable
Interval = tuple[datetime, datetime]


def intervals(changes: Changes, end: datetime) -> list[Interval]:
    """Periods when the entity was on, closing any still open at ``end``. Unavailable counts as off (a smart
    bulb switched off at the wall), except for short gaps with the light on at both ends (a restart)."""
    out, on_since, lost = [], None, None
    for t, on in sorted(changes, key=lambda c: c[0]):
        if on:
            if lost is not None and on_since is None and t - lost <= BRIDGE:
                on_since = out.pop()[0]
            elif on_since is None:
                on_since = t
            lost = None
        else:
            if on_since is not None:
                out.append((on_since, t))
                on_since = None
                lost = t if on is None else None
            elif on is False:
                lost = None
    if on_since is not None and on_since < end:
        out.append((on_since, end))
    return out


def transitions(changes: Changes) -> list[tuple[datetime, bool]]:
    """Real switch-ons and switch-offs; repeats of the same state are dropped, as is the first state.
    Going unavailable or coming back isn't a switching: the light's power needn't have changed."""
    out, prev = [], None
    for t, on in sorted(changes, key=lambda c: c[0]):
        if prev is not None and on is not None and on != prev:
            out.append((t, on))
        prev = on
    return out


def _median_between(samples: Sequence[Sample], times: list[datetime], a: datetime, b: datetime) -> float | None:
    i, j = bisect.bisect_left(times, a), bisect.bisect_right(times, b)
    return median(s.watts for s in samples[i:j]) if j > i else None


def steps(
    samples: Sequence[Sample],
    history: dict[str, Changes],
    since: datetime | None,
    until: datetime,
    side: tuple[timedelta, timedelta] = SIDE,
) -> list[dict]:
    """Switchings that ended between ``since`` and ``until``, each as the net change of every entity
    involved (+1 on, -1 off) and the meter's step across it. ``side`` is how far either side to look,
    wider for a smart plug, which reports less often than the meter."""
    times = [s.at for s in samples]
    changes = sorted((t, eid, on) for eid, ch in history.items() for t, on in transitions(ch))
    groups: list[list[tuple[datetime, str, bool]]] = []
    for c in changes:
        if groups and c[0] - groups[-1][-1][0] <= GROUP_GAP:
            groups[-1].append(c)
        else:
            groups.append([c])
    out = []
    for k, g in enumerate(groups):
        first, last = g[0][0], g[-1][0]
        if (since is not None and last <= since) or last > until or last - first > MAX_SPAN:
            continue
        if (k > 0 and first - groups[k - 1][-1][0] < QUIET) or (
            k + 1 < len(groups) and groups[k + 1][0][0] - last < QUIET
        ):
            continue
        net: dict[str, int] = {}
        for _, eid, on in g:
            net[eid] = net.get(eid, 0) + (1 if on else -1)
        net = {eid: n for eid, n in net.items() if n}
        before = _median_between(samples, times, first - side[1], first - side[0])
        after = _median_between(samples, times, last + side[0], last + side[1])
        if net and before is not None and after is not None:
            out.append({"c": net, "w": round(after - before, 1), "t": first.isoformat()})
    return out


def remember(store: list[dict], new: list[dict]) -> list[dict]:
    return (store + new)[-KEEP:]


def seen(store: list[dict]) -> Counter:
    """How many remembered switchings each entity was part of."""
    return Counter(eid for o in store for eid in o["c"])


def _solve(rows: list[tuple[dict[str, int], float]], ents: list[str]) -> dict[str, float]:
    """Ridge least squares by the normal equations, solved by Gaussian elimination."""
    idx = {e: i for i, e in enumerate(ents)}
    n = len(ents)
    a = [[0.0] * n for _ in range(n)]
    b = [0.0] * n
    for c, w in rows:
        items = [(idx[e], v) for e, v in c.items() if e in idx]
        for i, vi in items:
            b[i] += vi * w
            for j, vj in items:
                a[i][j] += vi * vj
    for i in range(n):
        a[i][i] += RIDGE
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(a[r][col]))
        a[col], a[piv], b[col], b[piv] = a[piv], a[col], b[piv], b[col]
        for r in range(col + 1, n):
            f = a[r][col] / a[col][col]
            if f:
                for k in range(col, n):
                    a[r][k] -= f * a[col][k]
                b[r] -= f * b[col]
    x = [0.0] * n
    for i in reversed(range(n)):
        x[i] = (b[i] - sum(a[i][k] * x[k] for k in range(i + 1, n))) / a[i][i]
    return dict(zip(ents, x, strict=True))


def _fit(rows: list[tuple[dict[str, int], float]]) -> dict[str, float]:
    """Non-negative fit: an entity fitted below zero is fixed at zero and the rest refitted."""
    ents = sorted({e for c, _ in rows for e in c})
    while True:
        x = _solve(rows, ents)
        worst = min(ents, key=lambda e: x[e], default=None)
        if worst is None or x[worst] >= 0:
            return {e: x.get(e, 0.0) for c, _ in rows for e in c}
        ents.remove(worst)


def _estimate(store: list[dict], fixed: dict[str, float]) -> tuple[dict[str, float], list]:
    """The fit, and the switchings it kept."""
    rows = []
    for o in store:
        c = {e: n for e, n in o["c"].items() if e not in fixed}
        if c:
            rows.append((c, o["w"] - sum(n * fixed[e] for e, n in o["c"].items() if e in fixed)))
    if not rows:
        return {}, []
    x = _fit(rows)
    for _ in range(2):
        resid = [abs(w - sum(n * x[e] for e, n in c.items())) for c, w in rows]
        limit = max(15.0, 4 * median(resid))
        kept = [r for r, e in zip(rows, resid, strict=True) if e <= limit]
        if len(kept) == len(rows) or not kept:
            break
        rows = kept
        x = _fit(rows)
    return x, rows


def estimate_all(store: list[dict], fixed: dict[str, float] | None = None) -> dict[str, float]:
    """Each entity's wattage, for entities seen in at least MIN_STEPS switchings.
    Entities with a fixed wattage are taken out of each step first. Switchings that disagree badly with
    the fit (another appliance changed at the same moment) are dropped and the fit repeated."""
    return {e: d["w"] for e, d in estimate_detail(store, fixed).items()}


def estimate_detail(store: list[dict], fixed: dict[str, float] | None = None) -> dict[str, dict]:
    """As ``estimate_all``, with how many switchings each figure rests on (``n``) and how far it could be out
    (``pm``): the typical miss of the switchings it was in, shrunk by how many there were."""
    x, rows = _estimate(store, fixed or {})
    count = Counter(e for c, _ in rows for e in c)
    misses: dict[str, list[float]] = {}
    for c, w in rows:
        miss = abs(w - sum(n * x[e] for e, n in c.items()))
        for e in c:
            misses.setdefault(e, []).append(miss)
    return {
        e: {"w": w, "n": count[e], "pm": round(1.4826 * median(misses[e]) / count[e] ** 0.5, 1)}
        for e, w in x.items()
        if count[e] >= MIN_STEPS
    }


def category_series(
    on: dict[str, list[Interval]], watts: dict[str, float], category: dict[str, str]
) -> dict[str, list[tuple[datetime, float]]]:
    """Watts per category over time, as step points."""
    deltas: dict[str, dict[datetime, float]] = {}
    for eid, spans in on.items():
        w = watts.get(eid)
        if not w:
            continue
        d = deltas.setdefault(category[eid], {})
        for a, b in spans:
            d[a] = d.get(a, 0.0) + w
            d[b] = d.get(b, 0.0) - w
    out = {}
    for cat, d in deltas.items():
        level, pts = 0.0, []
        for t in sorted(d):
            level += d[t]
            pts.append((t, max(0.0, level)))
        out[cat] = pts
    return out
