import { bars, card, columns, dayStack, h, heatmap, hideTip, lines, scatter, segments, table } from "./charts.js";

// State

const data = { live: null, history: null, days: [], devices: null, status: null };
const ui = { tab: "overview", range: 30, day: null, unit: "kwh", step: "days", where: "days" };
const tryOut = { solar: 4, sell: 15, move: 10, degrees: 1, battery: 10, flat: 25, milesPerKwh: 3.5, petrol: 140, mpg: 45 };

// Words and numbers

const CATS = {
  always_on: ["Always-on", "var(--c1)", "What the house never drops below: router, servers, standby, fridges idling."],
  cooking: ["Cooking", "var(--c2)", "Ovens, hobs, microwaves and other heating elements during the day."],
  ev: ["Car charging", "var(--c3)", "Taken from the charger itself."],
  lighting: ["Lighting", "var(--c4)", "Lights Home Assistant says are on, at the wattage learned for each."],
  kettle: ["Kettle", "var(--c5)", "Short bursts of about 2.4 to 3 kW."],
  background: ["Background", "var(--c6)", "The slow-moving rest: fridges running, pumps, TVs, computers."],
  late_night: ["Late-night load", "var(--c7)", "A large load that runs late in the evening."],
  laundry: ["Laundry", "var(--c8)", "Taken from the washing machine's own sensor."],
  heating: ["Heaters", "var(--c1)", "A heater holding a room's temperature, such as an oil radiator: about 1.1 kW, on for under a minute every few minutes."],
  unidentified: ["Unidentified", "var(--other)", "Used, but matching none of the patterns."],
  not_broken_down: ["Not broken down", "var(--other)", "Used while there were no live readings. Only the half-hourly total is known, less anything that measures itself."],
};
const ORDER = Object.keys(CATS);
const ownCats = () => Object.keys(data.devices?.labels ?? {}).filter((c) => !CATS[c]);
const catName = (c) => data.devices?.labels?.[c] ?? CATS[c]?.[0] ?? c.replaceAll("_", " ").replace(/^./, (x) => x.toUpperCase());
/** The eight plain colours belong to the built-in categories. Yours get the same colours with stripes. */
const catColor = (c) => CATS[c]?.[1] ?? (ownCats().includes(c) ? `hatch-${(ownCats().indexOf(c) % 8) + 1}` : "var(--other)");
const catHint = (c) => CATS[c]?.[2] ?? `Measured by ${(data.devices?.devices ?? []).filter((d) => d.category === c).map(deviceName).join(", ") || "its own sensor"}.`;
const place = (c) => (c === "not_broken_down" ? 1000 : c === "unidentified" ? 999 : ORDER.includes(c) ? ORDER.indexOf(c) : 100 + ownCats().indexOf(c));
const byOrder = (a, b) => place(a) - place(b);
const deviceName = (d) => d.called || d.label;
/** A device's name with its strip, if it is one socket of one: "Tapo power strip: socket 1". */
const plugName = (d) => {
  if (d.called || !d.parent || d.label === d.group) return deviceName(d);
  const own = d.label.startsWith(d.group) ? d.label.slice(d.group.length).trim() : d.label;
  return `${d.group}: ${own || d.label}`;
};

const C = { house: "var(--c1)", gas: "var(--c2)", car: "var(--c3)", fourth: "var(--c4)", grey: "var(--other)" };
const num = (v, nd = 0) => v.toLocaleString("en-GB", { minimumFractionDigits: nd, maximumFractionDigits: nd });
const gbp = (v, nd = Math.abs(v) >= 100 ? 0 : 2) => `${v < 0 ? "−" : ""}£${num(Math.abs(v), nd)}`;
const gbpAxis = (v) => `£${num(v, v % 1 ? 2 : 0)}`;
const kwh = (v) => `${num(v, Math.abs(v) >= 100 ? 0 : 1)} kWh`;
const kwhAxis = (v) => `${num(v, v % 1 ? 1 : 0)} kWh`;
const watts = (v) => (v >= 1000 ? `${num(v / 1000, 1)} kW` : `${num(v)} W`);
const temp = (v) => `${num(v, v % 1 ? 1 : 0)} °C`;
const sum = (xs) => xs.reduce((a, b) => a + (b || 0), 0);
const avg = (xs) => { const v = xs.filter((x) => x != null); return v.length ? sum(v) / v.length : null; };
const hhLabel = (i, n = 48) => { const m = Math.round((i * 1440) / n); return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`; };

// Days are plain dates, so they are handled as UTC midnight and never shift with the viewer's time zone.
const asDate = (iso) => new Date(`${iso}T00:00:00Z`);
const dayFmt = (opts) => { const f = new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", ...opts }); return (iso) => f.format(asDate(iso)); };
const shortDay = dayFmt({ day: "numeric", month: "short" });
const longDay = dayFmt({ weekday: "short", day: "numeric", month: "short", year: "numeric" });
const monthName = dayFmt({ month: "short", year: "2-digit" });
const addDays = (iso, n) => new Date(asDate(iso).getTime() + n * 864e5).toISOString().slice(0, 10);
const clock = (iso, opts = { hour: "2-digit", minute: "2-digit" }) =>
  new Intl.DateTimeFormat("en-GB", { timeZone: data.history?.timezone ?? "Europe/London", ...opts }).format(new Date(iso));

/** About `n` evenly spaced labels along an axis. */
const ticks = (labels, n = 8) => {
  const step = Math.max(1, Math.ceil(labels.length / n));
  return labels.map((label, i) => ({ i, label })).filter(({ i }) => i % step === 0);
};
const hours = (n) => Array.from({ length: n }, (_, i) => hhLabel(i, n));
const hourTicks = (n) => Array.from({ length: 8 }, (_, k) => ({ i: (k * n) / 8, label: hhLabel((k * n) / 8, n) }));

// Slices of history

function inRange(key) {
  const days = data.history.days.filter((d) => d[key]);
  return ui.range ? days.slice(-ui.range) : days;
}

/** Days as they are, or by week once there are too many to tell apart. */
function bucket(days, fields) {
  const weekly = days.length > 100;
  const groups = [];
  for (const d of days) {
    const back = (asDate(d.d).getUTCDay() + 6) % 7;
    const key = weekly ? addDays(d.d, -back) : d.d;
    if (groups.at(-1)?.key !== key) groups.push({ key, days: [] });
    groups.at(-1).days.push(d);
  }
  const value = (g, f) => { const v = g.days.map(f); return v.every((x) => x == null) ? null : sum(v); };
  return {
    weekly,
    per: weekly ? "week" : "day",
    labels: groups.map((g) => (weekly ? `Week of ${shortDay(g.key)}${g.days.length < 7 ? ` (${g.days.length} days)` : ""}` : longDay(g.key))),
    short: groups.map((g) => shortDay(g.key)),
    xTicks: ticks(groups.map((g) => shortDay(g.key))),
    values: fields.map((f) => groups.map((g) => value(g, f))),
  };
}

const numbersOf = (first, labels, series, fmt) => () => ({
  head: [first, ...series.map((x) => x.name)],
  rows: labels.map((l, i) => [l, ...series.map((x) => (x.values[i] == null ? null : fmt(x.values[i])))]).reverse(),
});

function columnCard({ title, says, how, days, parts, fmt, axis, line, wide }) {
  if (!days.length) return card({ title, empty: "No data for this yet.", how, wide });
  const b = bucket(days, [...parts.map((p) => p.get), ...(line ? [line.get] : [])]);
  const series = parts.map((p, i) => ({ name: p.name, color: p.color, values: b.values[i] }));
  const extra = line && { name: line.name, color: line.color, values: b.values.at(-1) };
  const all = extra ? [...series, extra] : series;
  return card({
    title: `${title} each ${b.per}`,
    says, how, wide,
    keys: [...series, ...(extra ? [{ ...extra, line: true }] : [])],
    draw: columns({ labels: b.labels, series, line: extra, yFmt: axis, fmt, xTicks: b.xTicks, short: b.short, total: true }),
    numbers: numbersOf(b.weekly ? "Week" : "Day", b.labels, all, fmt),
  });
}

/**
 * A line for each thing's use over time. `items` are { name, color, days, hours }, the last two Maps from when to
 * [kWh, pounds]. Anything missing is a gap, never zero.
 */
function trendCard({ title, items, how, empty }) {
  const hourly = ui.step === "hours", k = ui.unit === "gbp" ? 1 : 0;
  const choice = (key, options) => options.map(([v, name]) => h("button", { type: "button", "aria-pressed": String(ui[key] === v), onclick: () => { ui[key] = v; render(); } }, name));
  const controls = h("div", { class: "row" },
    h("div", { class: "pair", role: "group", "aria-label": "Energy or cost" }, choice("unit", [["kwh", "Energy"], ["gbp", "Cost"]])),
    h("div", { class: "pair", role: "group", "aria-label": "Detail" }, choice("step", [["days", "Each day"], ["hours", "Last 7 days by hour"]])));
  const times = items.flatMap((x) => [...x[ui.step].keys()]).sort();
  const all = [];
  if (times.length) {
    const next = hourly ? (t) => new Date(Date.parse(`${t}:00:00Z`) + 36e5).toISOString().slice(0, 13) : (t) => addDays(t, 1);
    for (let t = times[0]; t <= times.at(-1); t = next(t)) all.push(t);
  }
  const shown = !hourly && ui.range ? all.slice(-ui.range) : all;
  const weekly = !hourly && shown.length > 100;
  const groups = new Map();
  for (const t of shown) {
    const key = weekly ? addDays(t, -((asDate(t).getUTCDay() + 6) % 7)) : t;
    groups.set(key, [...(groups.get(key) ?? []), t]);
  }
  const at = [...groups.keys()];
  const series = items
    .map((x) => ({ name: x.name, color: x.color, off: x.off, total: sum(shown.map((t) => x[ui.step].get(t)?.[k])), values: at.map((g) => avg(groups.get(g).map((t) => x[ui.step].get(t)?.[k]))) }))
    .filter((x) => x.values.some((v) => v != null))
    .sort((a, b) => b.total - a.total);
  const hourName = (t) => `${longDay(t.slice(0, 10))}, ${t.slice(11)}:00`;
  const labels = at.map((t) => (hourly ? hourName(t) : weekly ? `Week of ${longDay(t)}` : longDay(t)));
  const short = at.map((t) => (hourly ? `${shortDay(t.slice(0, 10))} ${t.slice(11)}:00` : shortDay(t)));
  const xTicks = hourly ? at.map((t, i) => ({ i, label: shortDay(t.slice(0, 10)) })).filter(({ i }) => at[i].endsWith("T00")) : ticks(short);
  const small = (v) => (k ? gbp(v) : `${num(v, v < 10 ? 2 : 1)} kWh`);
  const fmt = (v) => `${small(v)}${weekly ? " a day" : ""}`;
  const ready = at.length > 1 && series.length;
  const box = card({
    wide: true,
    title,
    says: !ready ? null : `${series.length === 1 ? `${series[0].name}: ` : ""}${k ? "Cost" : "Energy"} ${hourly ? "in each hour of the last week" : weekly ? "per day, averaged over each week" : "each day"}. ${series.length > 1 ? (series.some((x) => x.off) ? `${series.filter((x) => x.off).map((x) => x.name).join(", ")} is hidden, as it dwarfs the rest: click its name to show it.` : `${series[0].name} is the largest. Click a name to hide it and see the others closer.`) : ""}`,
    empty: ready ? null : hourly ? "This needs a couple of hours of readings." : empty,
    keys: series.map((x) => ({ ...x, line: true })),
    draw: ready ? lines({ labels, series, yFmt: k ? gbpAxis : (v) => `${num(v, v % 1 ? (v < 1 ? 2 : 1) : 0)} kWh`, fmt, xTicks, short, zero: true }) : null,
    numbers: numbersOf(hourly ? "Hour" : weekly ? "Week" : "Day", labels, series, fmt),
    how,
  });
  box.querySelector("h3").after(controls);
  return box;
}

function categoryTrend() {
  const T = data.history.category_trend ?? { days: [], hours: [] };
  const maps = (rows) => {
    const out = {};
    // A category with nothing in a recorded day used nothing, but only once it exists.
    for (const r of rows) {
      for (const c of Object.keys(r.kwh)) out[c] ??= new Map();
      // On a filled-in day only what was measured all through it is known; the rest is a gap, not zero.
      for (const c of r.filled ? r.whole : Object.keys(out)) out[c]?.set(r.d, [r.kwh[c] ?? 0, r.gbp[c] ?? 0]);
    }
    return out;
  };
  const days = maps(T.days), hrs = maps(T.hours);
  const used = (m) => m && [...m.values()].some(([v]) => v > 0);
  const cats = [...new Set([...Object.keys(days), ...Object.keys(hrs)])].filter((c) => used(days[c]) || used(hrs[c])).sort(byOrder);
  return trendCard({
    title: "Each category over time",
    items: cats.map((c) => ({ name: catName(c), color: catColor(c), off: c === "ev" && cats.length > 1, days: days[c] ?? new Map(), hours: hrs[c] ?? new Map() })),
    empty: "This needs two full days recorded by Wattson.",
    how: ["From Wattson's own record, split into categories as it happened. A gap means part of that time wasn't recorded.", ...(T.days.some((r) => r.filled) ? [FILLED] : []), "The buttons at the top choose how many days to show. Beyond about 100 days, each point is the average day of one week.", "A category starts when it was created, so moving a device into one makes Background or Always-on drop on that day."],
  });
}

function deviceTrend() {
  const T = data.devices?.trend ?? { days: {}, hours: {} };
  const list = (data.devices?.devices ?? []).filter((d) => T.days[d.entity] || T.hours[d.entity]);
  const map = (rows) => new Map((rows ?? []).map(([t, ...v]) => [t, v]));
  const names = list.map((d) => d.called || (d.ups ? d.group : d.parent && d.label !== d.group ? `${d.group}: ${d.label}` : d.label));
  return trendCard({
    title: "Each device over time",
    // Sixteen looks: eight colours, then the same ones dashed.
    items: list.slice(0, 16).map((d, i) => ({ name: names.indexOf(names[i]) === i ? names[i] : `${names[i]} (${i + 1})`, color: i < 8 ? `var(--c${i + 1})` : `hatch-${i - 7}`, days: map(T.days[d.entity]), hours: map(T.hours[d.entity]) })),
    empty: "This needs two full days of readings. Until then, look at the last 7 days by hour.",
    how: ["From Home Assistant's hourly averages, which it keeps for good. Wattson reads up to 400 days. A gap means the device was offline or not yet added.", "Cost uses the price you paid in each hour. Before Octopus's records begin, it uses today's prices.", list.length > 16 && "Only the first sixteen devices are drawn. The others are in the chart of what each costs to run."].filter(Boolean),
  });
}

// Shared pieces

const tile = (label, value, note, hero) => h("div", { class: `tile${hero ? " hero" : ""}` }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note && h("div", { class: "note" }, note));
const tiles = (...xs) => h("div", { class: "tiles" }, xs);
const intro = (t) => h("p", { class: "intro" }, t);
const grid = (...xs) => h("div", { class: "grid" }, xs.flat());

const KINDS = { watch: "Check", save: "Saving", good: "Good", info: "Insight" };
function findings(list, links) {
  if (!list.length) return null;
  if (links && list.length > 5) {
    return h("div", {}, findings(list.slice(0, 4), links), h("details", { class: "more" }, h("summary", {}, `Show ${list.length - 4} more`), findings(list.slice(4), links)));
  }
  return h("div", { class: "findings" }, list.map((f) =>
    h("article", { class: `finding ${f.kind}` }, h("span", { class: "kind" }, KINDS[f.kind]), h("h3", {}, f.title),
      h("p", {}, f.text, links && " ", links && h("button", { class: "go", onclick: () => go(f.tab) }, `See ${TABS[f.tab].name}`)))));
}
const about = (tab) => findings(data.history.findings.filter((f) => f.tab === tab));

function rangeRow() {
  return h("div", { class: "row", role: "group", "aria-label": "Period" }, h("span", { class: "label" }, "Show"),
    [[30, "30 days"], [90, "90 days"], [365, "12 months"], [0, "Everything"]].map(([n, name]) =>
      h("button", { "aria-pressed": String(ui.range === n), onclick: () => { ui.range = n; render(); } }, name)));
}

const COST_NOTE = "Costs are what Octopus worked out for each half hour, so they match your bill.";
const FILLED = "Days the live readings missed are filled in from Octopus's half-hourly figures. Only what measures itself can be told apart there, plus loads on a timer; the rest is \"Not broken down\".";
const SETTLED = "These are settled meter readings, so they stop a day or two ago.";

// Tabs

/** When the meter was last heard from, if that is too long ago for the live figures to mean anything. */
function silentSince() {
  const s = data.status;
  return s?.last_reading && Date.now() - Date.parse(s.last_reading) > s.max_lag_minutes * 60_000 ? s.last_reading : null;
}
const moment = (iso) => clock(iso, { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" });

function silentNote() {
  const last = silentSince();
  return last && h("p", { class: "card stale", role: "status" }, h("strong", {}, `No live readings since ${moment(last)}. `),
    "Check that the Octopus Home Mini is on and connected to the Wi-Fi. Until it is back, days are filled in from Octopus's half-hourly figures, which arrive a day or two late.");
}

function overview() {
  const H = data.history, live = silentSince() ? null : data.live;
  const bill = H.insights.projected_bill;
  const power = live && Object.entries(live.power).filter(([, w]) => w > 0).sort(([a], [b]) => byOrder(a, b));
  const now = live?.insights.price_now, cheap = live?.insights.cheap_now, week = H.insights.forecast_7_days;
  const inside = H.insights.indoor_temperature, outside = live?.insights.outdoor_temperature;
  const costed = H.days.filter((d) => d.e?.gbp != null && d.g?.gbp != null).slice(-30);
  const perDay = avg(costed.map((d) => d.e.gbp + d.g.gbp + d.e.standing + d.g.standing));
  return [
    intro("What the house is doing now, what it will cost, and what stands out. Every chart has a short explanation under it."),
    tiles(
      bill && tile("Projected bill, gas and electricity", gbp(bill.value, 0), `${shortDay(bill.from)} to ${shortDay(bill.to)}${bill.previous_bill_gbp ? `. Last time: ${gbp(bill.previous_bill_gbp, 0)}` : ""}`, true),
      live && tile("Using now", watts(sum(Object.values(live.power))), `At ${clock(live.as_of)}`),
      live && tile("Electricity today", gbp(sum(Object.values(live.gbp)) + live.standing_gbp), `${kwh(sum(Object.values(live.kwh)))}, standing charge included`),
      now && tile("Electricity price now", `${num(now.value, 1)}p`, cheap?.value === "ON" ? (now.until ? `Cheap until ${clock(now.until)}` : "Cheap") : now.next_cheap_from ? `Cheap from ${clock(now.next_cheap_from)}` : "Full rate"),
      week && tile("Next 7 days", gbp(week.value, 0), `${gbp(week.value / 7)} a day, from the forecast`),
      perDay != null && tile("Average day", gbp(perDay), `Both fuels, last ${costed.length} settled days`),
      (inside?.value != null || outside?.value != null) && tile("Inside and outside", `${inside?.value != null ? num(inside.value, 1) : "–"} / ${outside?.value != null ? num(outside.value, 1) : "–"} °C`, "Average of the rooms, then outdoors"),
    ),
    power?.length ? grid(card({
      wide: true,
      title: "Where the power is going right now",
      keys: power.map(([c]) => ({ name: catName(c), color: catColor(c) })),
      draw: segments({ fmt: watts, parts: power.map(([c, w]) => ({ name: catName(c), value: w, color: catColor(c), darkText: c === "lighting" })) }),
      numbers: () => ({ head: ["Category", "Power", "Today", "Cost today"], rows: power.map(([c, w]) => [catName(c), watts(w), kwh(live.kwh[c] || 0), gbp(live.gbp[c] || 0)]) }),
      how: ["The average of the last five minutes of meter readings, split into categories. Anything on a measuring plug is exact. The rest is recognised by how much power it adds, for how long, and when.", "Always-on here is only the part of the baseload that nothing measures, so it is lower than the lowest the house drops to: the plugs' own share of that is in their categories.", "The guide tab says what each category means."],
    })) : null,
    h("h2", {}, "What stands out"),
    findings(H.findings, true) ?? h("p", { class: "empty" }, "Nothing yet. Findings appear as the data comes in."),
    grid(
      costCard(H.days.filter((d) => d.e?.gbp != null && d.g?.gbp != null).slice(-30)),
      unusual(),
    ),
  ];
}

function costCard(days) {
  const worst = days.length ? days.reduce((m, d) => (total(d) > total(m) ? d : m)) : null;
  function total(d) { return d.e.gbp + d.g.gbp + d.e.standing + d.g.standing; }
  return columnCard({
    wide: true,
    title: "Cost",
    says: worst && `The dearest day was ${longDay(worst.d)}, at ${gbp(total(worst))}.`,
    days, fmt: gbp, axis: gbpAxis,
    parts: [
      { name: "House electricity", color: C.house, get: (d) => d.e.gbp - d.e.ev_gbp },
      { name: "Gas", color: C.gas, get: (d) => d.g.gbp },
      { name: "Car", color: C.car, get: (d) => d.e.ev_gbp },
      { name: "Standing charges", color: C.grey, get: (d) => d.e.standing + d.g.standing },
    ],
    how: [COST_NOTE, "Standing charges are what you pay each day for being connected, whatever you use. Days appear once both fuels are settled, which takes up to two days."],
  });
}

function unusual() {
  const list = data.history.unusual;
  return h("section", { class: "card wide" }, h("h3", {}, "Days that stand out"),
    h("p", { class: "says" }, list.length ? "Days well away from what was normal at the time. Worth a thought about what was different." : "No day in the last three months was far from normal."),
    list.length ? table({ head: ["Day", "Fuel", "Used", "Normal", "Difference", "What we can tell"], rows: list.map((x) => [longDay(x.d), x.fuel === "gas" ? "Gas" : "Electricity", kwh(x.kwh), kwh(x.usual), `${x.kwh > x.usual ? "+" : "−"}${num(Math.abs(x.kwh - x.usual), 1)} kWh`, x.why]) }) : null,
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, "Electricity is compared with the middle of the 28 days before, car left out. It is listed when the gap is much bigger than the usual day-to-day spread, and at least 3 kWh. The last column is the part of the day that differed most."),
      h("p", {}, "Gas is compared with what the outdoor temperature predicts, so a cold day isn't unusual just for being cold."))));
}

function dayTab() {
  const { history: H, live } = data;
  const known = new Set([...H.days.filter((d) => d.e).map((d) => d.d), ...data.days]);
  const all = [...known].sort();
  if (!all.length) return [intro("No days recorded yet.")];
  if (!ui.day || !known.has(ui.day)) ui.day = all.at(-1);
  const at = all.indexOf(ui.day);
  const pick = (d) => { if (known.has(d)) { ui.day = d; render(); } };
  const body = h("div", {});
  fillDay(body, ui.day, live);
  return [
    intro("One day, minute by minute: what was on, when, and whether it was the cheap or the full rate. Move over the chart to see what made up each moment."),
    h("div", { class: "row" },
      h("button", { disabled: at <= 0, "aria-label": "Day before", onclick: () => pick(all[at - 1]) }, "←"),
      h("input", { type: "date", value: ui.day, min: all[0], max: all.at(-1), "aria-label": "Day", onchange: (e) => pick(e.target.value) }),
      h("button", { disabled: at >= all.length - 1, "aria-label": "Day after", onclick: () => pick(all[at + 1]) }, "→"),
      h("button", { disabled: at >= all.length - 1, onclick: () => pick(all.at(-1)) }, "Latest")),
    body,
  ];
}

/** The day's five-minute steps with each filled-in half hour drawn level across the steps that had no readings. */
function withFilled(detail, filled) {
  const n = detail?.n.length ?? 288, per = n / 48;
  const out = { n: [...(detail?.n ?? Array(n).fill(0))], w: {}, price: detail?.price, events: detail?.events ?? [], live: Boolean(detail) };
  for (const [c, v] of Object.entries(detail?.w ?? {})) out.w[c] = [...v];
  out.flat = Array(n).fill(false);
  for (const [slot, parts] of Object.entries(filled.slots)) {
    const at = Array.from({ length: per }, (_, k) => slot * per + k).filter((i) => !detail?.n[i]);
    for (const [c, k] of Object.entries(parts)) {
      out.w[c] ??= Array(n).fill(0);
      for (const i of at) out.w[c][i] = (k * 1000 * 2 * per) / at.length;
    }
    for (const i of at) { out.n[i] = 1; out.flat[i] = true; }
  }
  return out;
}

function filledSays(detail) {
  const n = detail.n.length, flat = detail.flat.filter(Boolean).length;
  if (flat === n) return "There were no live readings on this day, so it shows the average of each half hour from the meter.";
  const first = detail.flat.indexOf(true), last = detail.flat.lastIndexOf(true) + 1;
  const when = last - first === flat ? `from ${hhLabel(first, n)}${last === n ? "" : ` to ${hhLabel(last, n)}`}` : `for ${num((flat * 24) / n, 1)} hours in all`;
  return `There were no live readings ${when}, so that part shows the average of each half hour from the meter.`;
}

async function fillDay(body, day, live) {
  const H = data.history, rec = H.days.find((d) => d.d === day);
  let detail = null;
  if (data.days.includes(day)) {
    try {
      const r = await fetch(`api/day/${day}.json`);
      if (r.ok) detail = await r.json();
    } catch { /* fall back to half hours */ }
  }
  const cut = (H.tariff.full_p + H.tariff.cheap_p) / 2;
  const price = Array.from({ length: 48 }, (_, i) => rec?.e?.p?.[i] ?? detail?.price?.[i] ?? null);
  const out = [];
  const filled = H.filled?.[day];
  if (filled) detail = withFilled(detail, filled);
  const isToday = live?.day === day && !filled;

  const facts = [];
  if (rec?.e) facts.push(tile("Electricity", kwh(rec.e.kwh), rec.e.gbp != null ? `${gbp(rec.e.gbp + rec.e.standing)} with the standing charge` : "No cost from Octopus for this day"));
  else if (isToday) facts.push(tile("Electricity so far", kwh(sum(Object.values(live.kwh))), `${gbp(sum(Object.values(live.gbp)) + live.standing_gbp)} with the standing charge`));
  if (rec?.e?.ev > 0.05) facts.push(tile("Of which the car", kwh(rec.e.ev), gbp(rec.e.ev_gbp)));
  if (rec?.g) facts.push(tile("Gas", kwh(rec.g.kwh), rec.g.expected != null ? `${kwh(rec.g.expected)} expected for the weather` : rec.g.gbp != null ? gbp(rec.g.gbp) : null));
  if (rec?.t) facts.push(tile("Outside", temp(rec.t[0]), `${temp(rec.t[1])} to ${temp(rec.t[2])}`));
  if (facts.length) out.push(tiles(...facts));

  const strip = "The thin strip along the bottom is dark where you paid the full rate and pale where you paid the cheap rate. Smart car charging can make any half hour cheap, for the whole house.";
  if (detail) {
    const n = detail.n.length;
    const cats = Object.keys(detail.w).filter((c) => detail.w[c].some((v) => v > 0)).sort(byOrder);
    const series = cats.map((c) => ({ name: catName(c), color: catColor(c), values: detail.w[c].map((v, i) => (detail.n[i] ? v : null)) }));
    // Today's running totals are complete even if the record began part-way through the day.
    const energy = (filled ? Object.keys(filled.kwh).map((c) => ({ c, kwh: filled.kwh[c] })) : isToday ? Object.keys(live.kwh).map((c) => ({ c, kwh: live.kwh[c] })) : cats.map((c) => ({ c, kwh: sum(detail.w[c]) * (24 / n) / 1000 }))).filter((x) => x.kwh >= 0.005).sort((a, b) => b.kwh - a.kwh);
    const cost = (c) => (filled ? filled.gbp[c] ?? 0 : isToday ? live.gbp[c] ?? 0 : sum(detail.w[c].map((w, i) => (w * (24 / n) / 1000) * (price[Math.floor((i * 48) / n)] ?? 0) / 100)));
    const covered = detail.n.filter((x) => x).length / n;
    out.push(grid(
      card({
        wide: true,
        title: `Power through ${longDay(day)}`,
        says: filled ? filledSays(detail) : covered < 0.95 ? (isToday && silentSince() ? `The live readings stopped at ${clock(silentSince())}.` : isToday ? "So far. The latest few minutes are still being worked out." : "Part of this day wasn't recorded.") : null,
        keys: series,
        draw: dayStack({ labels: detail.n.map((_, i) => hhLabel(i, n)), series, price: detail.n.map((_, i) => price[Math.floor((i * 48) / n)]), full: cut, yFmt: watts, xTicks: hourTicks(n), short: hours(n) }),
        numbers: () => ({ head: ["Time", ...series.map((x) => x.name)], rows: detail.n.map((_, i) => i).filter((i) => i % 6 === 0).map((i) => [hhLabel(i, n), ...series.map((x) => (x.values[i] == null ? null : watts(x.values[i])))]) }),
        how: ["Height is power: how fast you were using electricity at that moment. The area is energy, which is what you pay for. A tall thin spike such as a kettle costs little; a low band that never stops costs a lot.", ...(filled ? [FILLED] : []), strip],
      }),
      card({
        title: "Where the electricity went",
        says: energy.length ? biggestSays(grouped(energy.map((x) => ({ c: x.c, value: x.kwh })), kwh), kwh) : null,
        draw: bars({ fmt: kwh, items: grouped(energy.map((x) => ({ c: x.c, value: x.kwh })), kwh) }),
        numbers: () => ({ head: ["Category", "Used", "Cost"], rows: energy.map((x) => [catName(x.c), kwh(x.kwh), gbp(cost(x.c))]) }),
        how: ["Energy per category for the day. Categories are recognised from the pattern of use, so expect some mistakes between appliances of similar power.", "The car here comes from live readings, and the figure at the top is what Octopus billed. They can differ, most of all on days rebuilt from saved readings without the charger's own data. Trust the one at the top."],
      }),
      detail.live || !filled ? eventsCard(detail.events) : null,
    ));
  } else if (rec?.e) {
    const series = [{ name: "House", color: C.house, values: rec.e.hh }];
    if (rec.e.ev_hh?.some((v) => v > 0)) series.push({ name: "Car", color: C.car, values: rec.e.ev_hh });
    out.push(grid(card({
      wide: true,
      title: `Electricity each half hour on ${longDay(day)}`,
      says: "This day was before the detailed record began, so it shows half hours from the meter.",
      keys: series,
      draw: columns({ labels: rec.e.hh.map((_, i) => `${hhLabel(i)} to ${hhLabel(i + 1)}`), series, yFmt: kwhAxis, fmt: (v) => `${num(v, 2)} kWh`, xTicks: hourTicks(48), short: hours(48), total: true }),
      numbers: numbersOf("From", rec.e.hh.map((_, i) => hhLabel(i)), series, (v) => `${num(v, 2)} kWh`),
      how: rec.e.gbp == null ? (rec.e.ev_est != null ? "Octopus has no costs for this day. The car comes from the charger's own sensor." : "Octopus has no costs or car split for this day, so the car is included in the house.") : SETTLED,
    })));
  }
  if (rec?.g) {
    const series = [{ name: "Gas", color: C.gas, values: rec.g.hh }];
    out.push(grid(card({
      wide: true,
      title: "Gas each half hour",
      draw: columns({ labels: rec.g.hh.map((_, i) => `${hhLabel(i)} to ${hhLabel(i + 1)}`), series, yFmt: kwhAxis, fmt: (v) => `${num(v, 1)} kWh`, xTicks: hourTicks(48), short: hours(48) }),
      numbers: numbersOf("From", rec.g.hh.map((_, i) => hhLabel(i)), series, (v) => `${num(v, 2)} kWh`),
      how: "Each column is the boiler heating rooms or water. The gas meter reports in half hours, so Wattson can't tell heating from hot water within one.",
    })));
  }
  if (body.isConnected || ui.day === day) body.replaceChildren(...out);
}

const BLIP = 0.05; // kWh: a switch-on smaller than this is noise in a list of what came on
const used = (e) => e.kwh ?? (e.watts * e.minutes) / 60000;
function eventsCard(events) {
  const all = [...events].sort((a, b) => b.start.localeCompare(a.start));
  const list = all.filter((e) => used(e) >= BLIP), blips = all.length - list.length;
  return h("section", { class: "card" }, h("h3", {}, "Switch-ons Wattson noticed"),
    h("p", { class: "says" }, list.length ? `${list.length} large load${list.length === 1 ? "" : "s"} came on${blips ? `, plus ${blips} brief blip${blips === 1 ? "" : "s"} under ${num(BLIP, 2)} kWh, not listed` : ""}.` : blips ? `Only ${blips} brief blip${blips === 1 ? "" : "s"}, each under ${num(BLIP, 2)} kWh.` : "No large loads were noticed."),
    list.length ? table({ head: ["Time", "What", "Power", "For", "Used"], rows: list.map((e) => [clock(e.start), e.appliance ? `${catName(e.category)}: ${e.appliance}` : catName(e.category), watts(e.watts), `${num(e.minutes, e.minutes < 10 ? 1 : 0)} min`, `${num(used(e), 2)} kWh`]) }) : null,
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"), h("p", {}, "Each is a jump in the whole-house reading that fits nothing already measured. The label is a best guess from its power, length and time of day. Ovens and hobs switch on and off as they cook, so a whole session is one line: its power is the average while the element was on. Only the latest 50 are kept for a day."))));
}

function heatCard(days) {
  const shown = days.slice(-60).reverse();
  if (!shown.length) return card({ title: "When the house uses electricity", empty: "No data for this yet." });
  const flat = shown.flatMap((d) => d.e.hh).filter((v) => v != null).sort((a, b) => a - b);
  const max = Math.max(0.1, flat[Math.floor(flat.length * 0.98)]);
  const perHour = Array.from({ length: 24 }, (_, i) => avg(shown.flatMap((d) => [d.e.hh[2 * i], d.e.hh[2 * i + 1]])));
  const peak = perHour.indexOf(Math.max(...perHour));
  const c = card({
    wide: true,
    title: "When the house uses electricity",
    says: `The busiest hour is usually ${hhLabel(peak, 24)} to ${hhLabel(peak + 1, 24)}. Columns that stand out are daily habits; single squares that stand out are one-offs.`,
    draw: heatmap({
      rows: shown.map((d, i) => ({ label: longDay(d.d), tick: i % 7 === 0 ? shortDay(d.d) : null, values: d.e.hh })),
      colLabel: (i) => `${hhLabel(i)} to ${hhLabel(i + 1)}`, colTicks: hourTicks(48), fmt: (v) => `${num(v, 2)} kWh`, max,
    }),
    numbers: () => ({ head: ["Hour", "Average use"], rows: perHour.map((v, i) => [hhLabel(i, 24), `${num(v, 2)} kWh`]) }),
    how: ["Each row is a day, newest at the top, and each square is half an hour, coloured by how much was used, as the scale shows. The car is left out where Octopus reports it separately.", "Look for heavy use in the early hours when everyone is asleep, and for a band that starts on a particular day, which means something changed."],
  });
  const scale = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  scale.setAttribute("width", 8 * 18);
  scale.setAttribute("height", 10);
  for (let i = 0; i < 8; i++) {
    const r = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    for (const [k, v] of Object.entries({ x: i * 18, width: 17, height: 10, class: `q-${i}` })) r.setAttribute(k, v);
    scale.append(r);
  }
  c.querySelector(".plot").before(h("div", { class: "scale" }, "0", scale, `${num(max, 1)} kWh or more in half an hour`));
  return c;
}

function electricity() {
  const H = data.history, days = inRange("e");
  const split = days.filter((d) => d.e.ev != null);
  const cats = H.categories;
  const recent = H.days.filter((d) => d.e?.ev != null).slice(-56);
  const isWeekend = (d) => [0, 6].includes(asDate(d.d).getUTCDay());
  const shape = (f) => Array.from({ length: 48 }, (_, i) => { const v = avg(recent.filter(f).map((d) => d.e.hh[i])); return v == null ? null : v * 2000; });
  const week = [{ name: "Weekdays", color: C.house, values: shape((d) => !isWeekend(d)) }, { name: "Weekends", color: C.gas, values: shape(isWeekend) }];
  const base = H.insights.base_load_change;
  const low = bucketLow(days);
  const ranked = Object.keys(cats.kwh).sort((a, b) => cats.gbp[b] - cats.gbp[a]).filter((c) => cats.kwh[c] > 0.05);
  return [
    intro("How much electricity the house uses, when, and on what."),
    about("electricity"),
    rangeRow(),
    grid(
      whereCard(),
      unexplainedCard(),
      baseloadCard(),
      columnCard({
        wide: true, title: "Electricity used", days, fmt: kwh, axis: kwhAxis,
        parts: [{ name: "House", color: C.house, get: (d) => d.e.kwh - (d.e.ev ?? d.e.ev_est ?? 0) }, { name: "Car", color: C.car, get: (d) => d.e.ev ?? d.e.ev_est }],
        how: [SETTLED, H.sources.electricity_costs_from && `Octopus reports the car separately from ${longDay(H.sources.electricity_costs_from)}. Before that the car comes from the charger's own sensor, where there is one. Earlier still, it is part of the house column.`].filter(Boolean),
      }),
      columnCard({
        wide: true, title: "House electricity by price", days: split, fmt: kwh, axis: kwhAxis,
        says: split.length ? `${num((100 * sum(split.map((d) => d.e.full_kwh))) / sum(split.map((d) => d.e.kwh - d.e.ev)))}% was at the full rate, about ${num(H.tariff.full_p / H.tariff.cheap_p, 1)} times the price of the cheap rate.` : null,
        parts: [{ name: "Full rate", color: C.house, get: (d) => d.e.full_kwh }, { name: "Cheap rate", color: C.grey, get: (d) => Math.max(0, d.e.kwh - d.e.ev - d.e.full_kwh) }],
        how: `The full rate is ${H.tariff.full_p}p and the cheap rate ${H.tariff.cheap_p}p per kWh. Cheap runs from ${H.tariff.cheap_from} to ${H.tariff.cheap_to}, plus any half hour Octopus uses to charge the car. The aim is a shorter blue part, by running things overnight.`,
      }),
      heatCard(days),
      card({
        title: "Where it goes, by cost",
        says: cats.days ? `Over the last ${cats.days} full day${cats.days === 1 ? "" : "s"} recorded by Wattson. ${biggestSays(grouped(ranked.map((c) => ({ c, value: cats.gbp[c] })), gbp), gbp, "cost the most")}` : null,
        empty: ranked.length && cats.days ? null : "This fills in after the first full day.",
        draw: ranked.length ? bars({ fmt: gbp, items: grouped(ranked.map((c) => ({ c, value: cats.gbp[c] })), gbp) }) : null,
        numbers: () => ({ head: ["Category", "Used", "Cost", "A year at this rate"], rows: ranked.map((c) => [catName(c), kwh(cats.kwh[c]), gbp(cats.gbp[c]), gbp((cats.gbp[c] * 365) / cats.days, 0)]) }),
        how: ["Ranked by money, not energy, because the car's cheap kWh cost far less than the oven's full-price ones.", `${NOT_SEPARATED} is Always-on, Background and Unidentified together: what the meter used that nothing measures and no pattern explains. Move over it to see the three. Each plug you add moves its share out of here.`, "A category made recently has only a few days in this total, so it looks small next to ones that have run all month."],
      }),
      typicalDay(recent, week),
      categoryTrend(),
      card({
        wide: true,
        title: "The lowest the house drops to",
        says: base ? `Now about ${base.base_load_w} W, against ${base.usual_w} W in the four weeks before. This is the baseload above.` : null,
        empty: low.labels.length > 1 ? null : "No data for this yet.",
        draw: low.labels.length > 1 ? lines({ labels: low.labels, series: [{ name: "Lowest level", color: C.house, values: low.values }], yFmt: watts, xTicks: low.xTicks, short: low.short, zero: true }) : null,
        numbers: numbersOf(low.weekly ? "Week" : "Day", low.labels, [{ name: "Lowest level", values: low.values }], watts),
        how: ["The average of the three quietest half hours each day, plugs and all. It is the cost of things that never go off. The Always-on category elsewhere is lower, because it leaves out what the plugs measure.", "A step up that stays means something new is always on, or a fridge or freezer is struggling. A Home Assistant alert turns on when it has clearly risen for most of a week."],
      }),
    ),
  ];
}

function typicalDay(recent, week) {
  return card({
    title: "A typical day",
    says: "Average power through the day over the last eight weeks, car left out.",
    empty: recent.length >= 14 ? null : "This needs two weeks of readings.",
    keys: week.map((x) => ({ ...x, line: true })),
    draw: recent.length >= 14 ? lines({ labels: week[0].values.map((_, i) => `${hhLabel(i)} to ${hhLabel(i + 1)}`), series: week, yFmt: watts, xTicks: hourTicks(48), short: hours(48), zero: true }) : null,
    numbers: numbersOf("From", week[0].values.map((_, i) => hhLabel(i)), week, watts),
    how: "Peaks show when the house is busiest. Where the weekend line sits above the weekday one, people are at home. The flat part in the early hours is the always-on load.",
  });
}

// Always-on, Background and Unidentified are all the meter less what Wattson can name. In a ranking they are one
// bar, so what is known reads first; the parts are in its hint and in the numbers.
const UNSEP = ["always_on", "background", "unidentified", "not_broken_down"];
const NOT_SEPARATED = "Not separated yet";
function grouped(items, fmt) {
  const known = items.filter((x) => !UNSEP.includes(x.c));
  const rest = items.filter((x) => UNSEP.includes(x.c) && x.value > 0);
  const out = known.map((x) => ({ name: catName(x.c), value: x.value, color: catColor(x.c), hint: catHint(x.c) }));
  if (rest.length) out.push({ name: NOT_SEPARATED, value: sum(rest.map((x) => x.value)), color: "var(--other)", hint: rest.map((x) => `${catName(x.c)} ${fmt(x.value)}`).join(", "), rest: true });
  return out.sort((a, b) => b.value - a.value);
}
function biggestSays(items, fmt, most = "was the largest") {
  const top = items.find((x) => !x.rest), rest = items.find((x) => x.rest);
  return [top && `Of what Wattson can name, ${top.name} ${most}, at ${fmt(top.value)}.`, rest && `${fmt(rest.value)} isn't separated yet.`].filter(Boolean).join(" ");
}

function bucketLow(days) {
  const weekly = days.length > 100;
  if (!weekly) return { weekly, labels: days.map((d) => longDay(d.d)), values: days.map((d) => d.e.low_w), short: days.map((d) => shortDay(d.d)), xTicks: ticks(days.map((d) => shortDay(d.d))) };
  const groups = [];
  days.forEach((d, i) => { if (i % 7 === 0) groups.push([]); groups.at(-1).push(d); });
  return { weekly, labels: groups.map((g) => `Week from ${shortDay(g[0].d)}`), values: groups.map((g) => avg(g.map((d) => d.e.low_w))), short: groups.map((g) => shortDay(g[0].d)), xTicks: ticks(groups.map((g) => shortDay(g[0].d))) };
}

function gas() {
  const H = data.history, days = inRange("g"), m = H.gas_model;
  const pts = H.days.filter((d) => d.g && d.t).slice(-365);
  const odd = new Set(H.unusual.filter((x) => x.fuel === "gas").map((x) => x.d));
  const R = H.recent, rooms = H.insights.indoor_temperature?.rooms ?? {};
  const times = R.gas.map((_, i) => new Date((R.start + i * 3600) * 1000));
  const hourLabel = (d) => clock(d, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const names = Object.keys(R.rooms);
  const roomLines = [...names.slice(0, 6).map((n, i) => ({ name: n, color: `var(--c${i + 1})`, values: R.rooms[n] })), { name: "Outside", color: C.grey, values: R.outdoor }].filter((x) => x.values.some((v) => v != null));
  const midnights = times.map((d, i) => ({ i, label: clock(d, { weekday: "short", day: "numeric" }), hour: clock(d, { hour: "2-digit", hourCycle: "h23" }) })).filter((x) => x.hour === "00");
  const perHour = Array.from({ length: 24 }, (_, i) => { const v = days.slice(-30).map((d) => (d.g.hh[2 * i] ?? 0) + (d.g.hh[2 * i + 1] ?? 0)); return avg(v); });
  const roomHow = ["Hours to lose 1 °C is with the heating off and 12 °C warmer inside than out, learned from quiet nights. Longer is better insulated.", "Hours to gain 1 °C is with the boiler working hard. A dash means there isn't enough data yet: it needs 20 suitable hours of readings."];
  return [
    intro("What heating and hot water use, how that follows the weather, and how well the rooms hold their heat."),
    about("gas"),
    rangeRow(),
    grid(
      columnCard({
        wide: true, title: "Gas used", days, fmt: kwh, axis: kwhAxis,
        parts: [{ name: "Used", color: C.gas, get: (d) => d.g.kwh }],
        line: days.every((d) => d.g.expected != null) || (days.length <= 100 && days.some((d) => d.g.expected != null)) ? { name: "Expected for the weather", color: "var(--ink-2)", get: (d) => d.g.expected } : null,
        how: [SETTLED, "The line is what your own past use says a day that cold should take. Columns well above it are worth a look: heating left on, a window open, or a lot of hot water."],
      }),
      card({
        title: "Gas against the temperature outside",
        says: m ? `Below about ${m.balance} °C, each degree colder adds ${num(m.slope, 0)} kWh a day. Above it you use about ${num(m.base)} kWh, for hot water and cooking.` : null,
        empty: pts.length >= 14 ? null : "This needs two weeks of gas and outdoor temperatures.",
        keys: [{ name: "A day", color: C.gas }, { name: "Unusual day", color: "var(--c1)" }, { name: "Expected", color: "var(--ink-2)", line: true }],
        draw: pts.length >= 14 ? scatter({
          points: pts.map((d) => ({ x: d.t[0], y: d.g.kwh, label: longDay(d.d), flag: odd.has(d.d) })),
          curve: m && ((t) => m.base + m.slope * Math.max(0, m.balance - t)),
          xFmt: temp, yFmt: kwhAxis, xName: "Average temperature outside", yName: "kWh of gas",
          colors: { point: C.gas, flag: "var(--c1)", curve: "var(--ink-2)" },
        }) : null,
        numbers: () => ({ head: ["Day", "Outside", "Gas", "Expected"], rows: [...pts].reverse().map((d) => [longDay(d.d), temp(d.t[0]), kwh(d.g.kwh), d.g.expected != null ? kwh(d.g.expected) : null]) }),
        how: ["Each dot is a day. Colder days are to the left and use more gas, so the dots slope down to a flat part where the heating is off.", "The steeper the slope, the more heat the house loses. Insulation or a lower thermostat would show up here as dots falling below the line."],
      }),
      card({
        title: "When the boiler runs",
        says: "Average gas in each hour of the day, over the last 30 days shown.",
        empty: days.length ? null : "No data for this yet.",
        draw: days.length ? columns({ labels: perHour.map((_, i) => `${hhLabel(i, 24)} to ${hhLabel(i + 1, 24)}`), series: [{ name: "Gas", color: C.gas, values: perHour }], yFmt: kwhAxis, fmt: (v) => `${num(v, 1)} kWh`, xTicks: hourTicks(24), short: hours(24), height: 300 }) : null,
        numbers: numbersOf("From", perHour.map((_, i) => hhLabel(i, 24)), [{ name: "Gas", values: perHour }], (v) => `${num(v, 1)} kWh`),
        how: "Tall columns are when the heating and hot water are working hardest. Heat put in just before everyone goes out or to bed is the easiest to cut.",
      }),
      card({
        wide: true,
        title: "Room temperatures, last two weeks",
        says: Object.keys(rooms).length > 1 ? coolestRoom(rooms) : null,
        empty: roomLines.length ? null : "Add indoor temperature sensors under house.rooms in config.yaml.",
        keys: roomLines.map((x) => ({ ...x, line: true })),
        draw: roomLines.length ? lines({ labels: times.map(hourLabel), series: roomLines, yFmt: temp, xTicks: midnights, short: times.map((d) => clock(d, { weekday: "short", hour: "2-digit", minute: "2-digit" })) }) : null,
        numbers: numbersOf("Hour", times.map(hourLabel), roomLines, temp),
        how: "Hourly averages. Click a name above the chart to hide it: without the outside line, the rooms spread out. A room that drops quickly overnight loses heat fastest. A room that stays warm while the others fall has its own heat source, or better insulation.",
      }),
      Object.keys(rooms).length ? h("section", { class: "card wide" }, h("h3", {}, "How each room holds its heat"),
        table({ head: ["Room", "Latest", "30-day average", "Coldest in 30 days", "Hours to lose 1 °C", "Hours to gain 1 °C"], rows: Object.entries(rooms).map(([n, r]) => [n, r.latest_c != null ? temp(r.latest_c) : null, r.average_30d_c != null ? temp(r.average_30d_c) : null, r.lowest_30d_c != null ? temp(r.lowest_30d_c) : null, r.hours_to_lose_1c, r.hours_to_gain_1c]) }),
        h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"), roomHow.map((p) => h("p", {}, p))))) : null,
    ),
  ];
}

function coolestRoom(rooms) {
  const list = Object.entries(rooms).filter(([, r]) => r.average_30d_c != null).sort((a, b) => a[1].average_30d_c - b[1].average_30d_c);
  if (list.length < 2) return null;
  const [a, b] = [list[0], list.at(-1)];
  return `${a[0]} is the coolest, averaging ${temp(a[1].average_30d_c)} over 30 days. ${b[0]} is the warmest, at ${temp(b[1].average_30d_c)}.`;
}

function car() {
  const H = data.history, days = inRange("e").filter((d) => d.e.ev != null);
  const last = H.insights.last_car_charge;
  if (!last) return [intro("What charging the car costs."), h("p", { class: "empty" }, "Octopus hasn't reported any car charging separately. That needs a tariff such as Intelligent Octopus Go.")];
  const use = sum(days.map((d) => d.e.ev)), cost = sum(days.map((d) => d.e.ev_gbp));
  const perHour = Array.from({ length: 24 }, (_, i) => sum(days.map((d) => (d.e.ev_hh[2 * i] ?? 0) + (d.e.ev_hh[2 * i + 1] ?? 0))));
  const pence = use ? (100 * cost) / use : 0;
  const t = H.tariff;
  const cars = carParts(days);
  const lastCar = H.cars?.charges.findLast((c) => c.start < last.ended && c.end > last.started)?.car;
  const partsOf = (k, whole) => (cars.length ? cars.map((c) => ({ name: c.name, color: c.color, get: (d) => c.of(d)[k] })) : [{ name: "Car", color: C.car, get: whole }]);
  return [
    intro("What charging the car costs, when it happens, and how that compares with petrol."),
    about("car"),
    rangeRow(),
    tiles(
      tile("Put into the car", kwh(use), `Over ${days.length} days`),
      tile("Cost", gbp(cost), `${num(pence, 1)}p per kWh on average`),
      tile("At the full rate it would be", gbp((use * t.full_p) / 100), `Smart charging saved ${gbp((use * t.full_p) / 100 - cost)}`),
      tile("Last charge", gbp(last.value), `${lastCar ? `${lastCar}, ` : ""}${kwh(last.kwh)} from ${clock(last.started, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })}`),
    ),
    grid(
      cars.length ? perCar(cars, days) : null,
      columnCard({
        wide: true, title: cars.length > 1 ? "Energy into each car" : "Energy into the car", days, fmt: kwh, axis: kwhAxis,
        parts: partsOf(0, (d) => d.e.ev),
        how: ["This is what Octopus bills as car charging, taken from your charger's smart schedule. A charge that runs past midnight counts on both days.", SETTLED],
      }),
      cars.length ? columnCard({
        wide: true, title: "Cost of charging each car", days, fmt: gbp, axis: gbpAxis,
        parts: partsOf(1, (d) => d.e.ev_gbp),
        how: ["What Octopus charged for each half hour the car was charging, without the standing charge.", SETTLED],
      }) : null,
      cars.length ? chargeList(days) : null,
      card({
        title: "When the car charges",
        says: "Energy by hour of the day, for the period chosen above.",
        draw: columns({ labels: perHour.map((_, i) => `${hhLabel(i, 24)} to ${hhLabel(i + 1, 24)}`), series: [{ name: "Car", color: C.car, values: perHour }], yFmt: kwhAxis, fmt: kwh, xTicks: hourTicks(24), short: hours(24) }),
        numbers: numbersOf("From", perHour.map((_, i) => hhLabel(i, 24)), [{ name: "Car", values: perHour }], kwh),
        how: "Octopus picks the hours. Charging outside the usual cheap hours is still billed at the cheap rate when Octopus schedules it, and the rest of the house gets that rate too. That makes it a good moment to run the washing machine.",
      }),
      perMile(pence),
    ),
  ];
}

const CAR_COLORS = [C.car, "var(--c7)", "var(--c4)", "var(--c5)"];
const NOT_KNOWN = "Car not known";

/** Each car charged in these days, and what no car could be put to: { name, color, of(day) -> [kWh, pounds] }. */
function carParts(days) {
  // Colours go by first appearance in the whole record, so a car keeps its colour whatever period is shown.
  const names = [...new Set((data.history.cars?.charges ?? []).map((c) => c.car))];
  const seen = names.filter((n) => days.some((d) => d.e.cars?.[n]));
  if (!seen.length) return [];
  const rest = (d) => [0, 1].map((k) => Math.max(0, [d.e.ev, d.e.ev_gbp][k] - sum(Object.values(d.e.cars ?? {}).map((c) => c[k]))));
  const out = seen.map((n) => ({ name: n, color: CAR_COLORS[names.indexOf(n) % CAR_COLORS.length], of: (d) => d.e.cars?.[n] ?? [0, 0] }));
  if (sum(days.map((d) => rest(d)[0])) > 0.5) out.push({ name: NOT_KNOWN, color: C.grey, of: rest });
  return out;
}

/** The charges that began in the days shown. */
function chargesIn(days) {
  const from = days[0]?.d ?? "", to = days.at(-1)?.d ?? "";
  const localDay = (t) => new Date(t).toLocaleDateString("en-CA", { timeZone: data.history.timezone });
  return data.history.cars.charges.filter((c) => localDay(c.start) >= from && localDay(c.start) <= to);
}

const pencePer = (kWh, pounds) => (kWh > 0.05 ? `${num((100 * pounds) / kWh, 1)}p` : null);
const chargeTime = (t) => clock(t, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

function perCar(cars, days) {
  const list = chargesIn(days), full = data.history.tariff.full_p;
  const rows = cars.map((c) => {
    const use = sum(days.map((d) => c.of(d)[0])), cost = sum(days.map((d) => c.of(d)[1]));
    const mine = list.filter((x) => x.car === c.name), known = c.name !== NOT_KNOWN;
    return [c.name, kwh(use), gbp(cost), pencePer(use, cost), gbp((use * full) / 100 - cost), known ? num(mine.length) : null, mine.length ? kwh(sum(mine.map((x) => x.kwh)) / mine.length) : null, mine.length ? chargeTime(mine.at(-1).start) : null];
  });
  const top = cars.filter((c) => c.name !== NOT_KNOWN).map((c) => [c.name, sum(days.map((d) => c.of(d)[1]))]).sort((a, b) => b[1] - a[1]);
  const since = data.history.cars.since;
  return h("section", { class: "card wide" },
    h("h3", {}, "Each car"),
    h("p", { class: "says" }, top.length > 1 ? `${top[0][0]} cost the most: ${gbp(top[0][1])}, against ${gbp(top[1][1])} for ${top[1][0]}.` : `Only ${top[0][0]} charged in this period.`),
    table({ head: ["Car", "Energy", "Cost", "Per kWh", "Saved against the full rate", "Charges", "Usual charge", "Last plugged in"], rows }),
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, `Your charging app records which car was plugged in, from ${longDay(since)}. Wattson matches those times to the half hours Octopus billed as car charging, so the cars add up to the bill. Anything before that, or with no car recorded, is "${NOT_KNOWN}".`),
      h("p", {}, "A charge counts from plugging in to unplugging, on the day it was plugged in. If the cars were swapped within a half hour, it goes to the one plugged in for longer."))));
}

function chargeList(days) {
  const list = chargesIn(days).slice(-15).reverse();
  return h("section", { class: "card wide" },
    h("h3", {}, "Latest charges"), h("p", { class: "says" }, "Octopus settles a day or two later, so the newest charge can be missing or still growing."),
    list.length ? table({ head: ["Plugged in", "Unplugged", "Car", "Energy", "Cost", "Per kWh"], rows: list.map((c) => [chargeTime(c.start), chargeTime(c.end), c.car, kwh(c.kwh), gbp(c.gbp), pencePer(c.kwh, c.gbp)]) }) : h("p", { class: "empty" }, "No charges in this period."));
}

function perMile(pence) {
  const result = h("p", { class: "result" }), note = h("p", { class: "says" });
  const work = () => {
    const e = pence / tryOut.milesPerKwh, p = (tryOut.petrol * 4.546) / tryOut.mpg;
    result.textContent = `${num(e, 1)}p a mile, against ${num(p, 1)}p for petrol`;
    note.textContent = `Over 1,000 miles that is ${gbp(e * 10)} instead of ${gbp(p * 10)}.`;
  };
  const field = (label, key, step, unit) => h("label", {}, h("span", {}, label), h("input", { type: "number", min: step, step, value: tryOut[key], oninput: (e) => { if (+e.target.value > 0) { tryOut[key] = +e.target.value; work(); } } }), h("output", {}, unit));
  work();
  return h("section", { class: "card" }, h("h3", {}, "Cost per mile"), result, note,
    h("div", { class: "try" }, field("How far it goes on 1 kWh", "milesPerKwh", 0.1, "miles"), field("Petrol price", "petrol", 1, "p a litre"), field("Petrol car's economy", "mpg", 1, "mpg")),
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"), h("p", {}, "The electricity price is what you actually paid over the period chosen. The other three are examples to change: the car's dashboard shows its miles per kWh. About a tenth of the electricity is lost while charging, which this ignores."))));
}

function billTab() {
  const H = data.history, bill = H.insights.projected_bill;
  if (!bill) return [intro("Where the bill is heading."), h("p", { class: "empty" }, "This needs a week of settled readings.")];
  const parts = [["Electricity", bill.electricity, C.house], ["Gas", bill.gas, C.gas]].filter(([, p]) => p);
  const span = Math.round((asDate(bill.to) - asDate(bill.from)) / 864e5) + 1;
  const dates = Array.from({ length: span }, (_, i) => addDays(bill.from, i));
  const byDay = Object.fromEntries(H.days.map((d) => [d.d, d]));
  const dayCost = (d) => { const x = byDay[d]; return x?.e?.gbp != null && (!bill.gas || x.g?.gbp != null) ? x.e.gbp + x.e.standing + (x.g ? x.g.gbp + x.g.standing : 0) : null; };
  let run = 0, lastIdx = -1;
  const actual = dates.map((d, i) => { const c = dayCost(d); if (c == null || lastIdx !== i - 1) return null; lastIdx = i; return (run += c); });
  const projected = dates.map((_, i) => (i < lastIdx ? null : run + ((bill.value - run) * (i - lastIdx)) / Math.max(1, span - 1 - lastIdx)));
  const series = [{ name: "Settled", color: C.house, values: actual }, { name: "Projected", color: C.grey, values: projected }];
  const months = byMonth(H.days);
  const monthCard = (title, key, color) => {
    const list = months.filter((m) => m[key] != null);
    const label = (m) => `${monthName(`${m.m}-01`)}${m[`${key}Days`] < m.len ? ` (${m[`${key}Days`]} of ${m.len} days)` : ""}`;
    const whole = list.filter((m) => m[`${key}Days`] === m.len);
    const now = whole.at(-1), then = now && whole.find((m) => m.m === `${+now.m.slice(0, 4) - 1}${now.m.slice(4)}`);
    return card({
      title,
      says: then ? `${monthName(`${now.m}-01`)} used ${num(Math.abs(100 * (now[key] / then[key] - 1)))}% ${now[key] > then[key] ? "more" : "less"} than a year earlier.` : null,
      empty: list.length ? null : "No data for this yet.",
      draw: list.length ? columns({ labels: list.map(label), series: [{ name: title, color, values: list.map((m) => m[key]) }], yFmt: kwhAxis, fmt: (v) => `${num(v)} kWh`, xTicks: ticks(list.map((m) => monthName(`${m.m}-01`)), 7) }) : null,
      numbers: () => ({ head: ["Month", "Used", "Cost with standing charge"], rows: [...list].reverse().map((m) => [label(m), `${num(m[key])} kWh`, m[`${key}Gbp`] != null ? gbp(m[`${key}Gbp`]) : null]) }),
      how: "Energy rather than cost, so price changes don't hide what you changed. Costs are in the table, for months where Octopus gives them for every day.",
    });
  };
  return [
    intro("What this bill will come to, how it is adding up, and how the months compare."),
    about("bill"),
    tiles(
      tile("Projected bill", gbp(bill.value, 0), `${shortDay(bill.from)} to ${shortDay(bill.to)}`, true),
      ...parts.map(([n, p]) => tile(n, gbp(p.total_gbp, 0), `${gbp(p.used_so_far_gbp)} used so far`)),
      bill.previous_bill_gbp && tile("Last bill", gbp(bill.previous_bill_gbp, 0), "The same length of time before"),
    ),
    grid(
      card({
        wide: true,
        title: "What makes up the bill",
        keys: [{ name: "Electricity", color: C.house }, { name: "Gas", color: C.gas }, { name: "Standing charges", color: C.grey }],
        draw: segments({ fmt: (v) => gbp(v, 0), parts: [...parts.map(([name, p, color]) => ({ name, color, value: p.used_so_far_gbp + p.still_to_come_gbp })), { name: "Standing charges", color: C.grey, value: sum(parts.map(([, p]) => p.standing_charge_gbp)) }] }),
        numbers: () => ({ head: ["", "Used so far", "Still to come", "Standing charge", "Total"], rows: parts.map(([n, p]) => [n, gbp(p.used_so_far_gbp), gbp(p.still_to_come_gbp), gbp(p.standing_charge_gbp), gbp(p.total_gbp)]) }),
        how: "Standing charges are fixed: no saving touches them.",
      }),
      card({
        wide: true,
        title: "How the bill adds up",
        says: `${bill.days_settled} of ${bill.days_in_period} days are settled for electricity. The rest is a forecast.`,
        keys: series.map((x) => ({ ...x, line: true })),
        draw: lines({ labels: dates.map(longDay), series, yFmt: gbpAxis, fmt: gbp, xTicks: ticks(dates.map(shortDay)), short: dates.map(shortDay), zero: true }),
        numbers: numbersOf("Day", dates.map(longDay), series, gbp),
        how: [COST_NOTE, "Electricity still to come is your average over the last four weeks, car included.", bill.weather_adjusted ? (H.outlook?.weather_service ? "Gas still to come follows the weather forecast, then what is normal for the time of year. A cold snap will push it up." : "Gas still to come follows the weather forecast, then assumes weather like the last fortnight's. A cold snap will push it up.") : "Gas still to come is your recent average. With an outdoor temperature sensor it would follow the forecast."],
      }),
      pricesCard(),
      monthCard("Electricity each month", "e", C.house),
      monthCard("Gas each month", "g", C.gas),
    ),
  ];
}

const PRICE_SOURCE = {
  home_assistant: "Followed automatically from Home Assistant's Octopus Energy integration, which has the prices a day ahead.",
  billed: "Followed automatically from what Octopus billed lately.",
  config: "Typed into Wattson's settings.",
};

function pricesCard() {
  const t = data.history.tariff, next = t.coming;
  const p = (v) => `${num(v, 2)}p`;
  const list = [...(t.history ?? [])].reverse();
  return h("section", { class: "card wide" }, h("h3", {}, "What you pay for electricity"),
    h("p", { class: "says" }, `${p(t.full_p)} per kWh, or ${p(t.cheap_p)} from ${t.cheap_from} to ${t.cheap_to}, plus ${p(t.standing_p)} a day. ${PRICE_SOURCE[t.source]}`),
    next ? h("p", { class: "says" }, h("b", {}, `From ${longDay(next.from)}: ${p(next.new.full_p)} and ${p(next.new.cheap_p)}.`)) : null,
    list.length > 1 ? table({ head: ["From", "Full rate", "Cheap rate", "Change in the full rate"], rows: list.map((x, i) => [longDay(x.from), p(x.full_p), p(x.cheap_p), list[i + 1] ? `${x.full_p > list[i + 1].full_p ? "+" : "−"}${num(Math.abs(100 * (x.full_p / list[i + 1].full_p - 1)))}%` : null]) }) : null,
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, "The table is worked out from your bills, so it starts when Octopus began giving costs. Forecasts and savings use the prices at the top, while past costs stay at what you paid then."))));
}

function byMonth(days) {
  const out = {};
  for (const d of days) {
    const m = d.d.slice(0, 7);
    const x = (out[m] ??= { m, len: new Date(Date.UTC(+m.slice(0, 4), +m.slice(5), 0)).getUTCDate(), eDays: 0, gDays: 0, eGbp: 0, gGbp: 0 });
    for (const k of ["e", "g"]) {
      if (!d[k]) continue;
      x[k] = (x[k] ?? 0) + d[k].kwh;
      x[`${k}Days`] += 1;
      x[`${k}Gbp`] = d[k].gbp == null || x[`${k}Gbp`] == null ? null : x[`${k}Gbp`] + d[k].gbp + d[k].standing;
    }
  }
  return Object.values(out).sort((a, b) => a.m.localeCompare(b.m));
}

const COMPASS = { N: "north", NE: "north-east", E: "east", SE: "south-east", S: "south", SW: "south-west", W: "west", NW: "north-west" };
const compass = (deg) => Object.values(COMPASS)[Math.round(deg / 45) % 8];
const windOf = (d) => (d.mph == null ? null : `${num(d.mph)} mph${d.from == null ? "" : ` from the ${compass(d.from)}`}`);
const mphAxis = (v) => `${num(v)} mph`;

/** What heating should cost: day by day, and at any wind speed. Needs the weather service. */
function heatingCards(H, days) {
  const heat = H.outlook.heating, list = days.filter((d) => d.heat);
  if (!heat || !list.length) return H.outlook.weather_service ? [] : [card({ wide: true, title: "Heating cost and the wind", empty: "This needs the weather service turned on: house.weather_service in config.yaml." })];
  const out = [], labels = list.map((d) => longDay(d.d)), short = list.map((d) => shortDay(d.d));
  // What sunshine saves comes off the cold first, so the columns add up to the cost.
  const series = [
    { name: "Cold, less sunshine", color: C.gas, values: list.map((d) => Math.max(0, d.heat.cold + d.heat.sun)) },
    { name: "Wind", color: C.house, values: list.map((d) => d.heat.wind + Math.min(0, d.heat.cold + d.heat.sun)) },
  ];
  const all = sum(list.map((d) => d.heat.gbp)), wind = sum(list.map((d) => d.heat.wind));
  const learned = { wind: "wind speed", sun: "sunshine", before: "how cold the day before was" };
  out.push(card({
    wide: true,
    title: `Heating cost for the next ${list.length} days`,
    says: `About ${gbp(all, 0)} in all${wind > 0 ? `, of which the wind is about ${gbp(wind, 0)}` : ""}.`,
    keys: series,
    draw: columns({ labels: list.map((d, i) => `${labels[i]}, ${temp(d.temp)}, ${windOf(d)}`), short, series, range: { lo: list.map((d) => d.heat.lo), hi: list.map((d) => d.heat.hi) }, yFmt: gbpAxis, fmt: gbp, xTicks: ticks(short, 14), total: true }),
    numbers: () => ({ head: ["Day", "Outside", "Wind speed", "For the cold", "For the wind", "Saved by sunshine", "Heating", "Likely range"], rows: list.map((d, i) => [labels[i], temp(d.temp), windOf(d), gbp(d.heat.cold), gbp(d.heat.wind), gbp(-d.heat.sun), gbp(d.heat.gbp), `${gbp(d.heat.lo)} to ${gbp(d.heat.hi)}`]) }),
    how: [`Gas for heating only: hot water, cooking and the standing charge are left out. Learned from ${heat.days} days of your own gas use against the temperature and ${heat.uses.map((u) => learned[u]).join(", ").replace(/, ([^,]*)$/, " and $1")}.`, "Each day uses its own forecast wind speed, averaged over the day. The wind's share is the extra gas compared with still air at the same temperature. The thin bar is the range eight days in ten should fall in."],
  }));
  const speeds = [{ name: "Wind speed", color: C.house, values: list.map((d) => d.mph) }];
  const blowy = list.reduce((m, d) => (d.mph > m.mph ? d : m));
  out.push(card({
    wide: true,
    title: "Wind speed",
    says: `The windiest looks like ${longDay(blowy.d)}, averaging ${windOf(blowy)}.`,
    draw: lines({ labels: list.map((d, i) => `${labels[i]}${d.from == null ? "" : `, from the ${compass(d.from)}`}`), short, series: speeds, yFmt: mphAxis, xTicks: ticks(short, 14), zero: true }),
    numbers: () => ({ head: ["Day", "Average wind speed", "From"], rows: list.map((d, i) => [labels[i], mphAxis(d.mph), d.from == null ? null : compass(d.from)]) }),
    how: "The average over the whole day, 10 metres up, from Open-Meteo. Gusts are higher, and a sheltered garden reads lower. Wind forecasts are a rough guide after five or six days.",
  }));
  const by = heat.by_speed;
  if (by?.lines.length) {
    const colors = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)", "var(--c7)"];
    const temps = by.lines.map((l, i) => ({ name: temp(l.t), color: colors[i % colors.length], values: l.gbp }));
    const at = by.mph.map((v) => `${v} mph`), eg = by.lines.find((l) => l.t === 0) ?? by.lines[0], top = by.mph.at(-1);
    out.push(card({
      wide: true,
      title: "Heating cost by wind speed",
      says: `A day at ${temp(eg.t)} costs about ${gbp(eg.gbp[0])} to heat in still air and ${gbp(eg.gbp[top])} at ${top} mph.`,
      keys: temps.map((x) => ({ ...x, line: true })),
      draw: lines({ labels: at, short: at, series: temps, yFmt: gbpAxis, fmt: gbp, xTicks: ticks(at, 10), zero: true }),
      numbers: () => ({ head: ["Wind speed", ...temps.map((x) => x.name)], rows: by.mph.filter((v) => v % 5 === 0 || v === top).map((v) => [`${v} mph`, ...by.lines.map((l) => gbp(l.gbp[v]))]) }),
      how: ["Find the day's average wind speed along the bottom and read off the line nearest its average temperature. It is for a dull day that follows one much like it: sunshine makes it cheaper.", "The colder it is, the more each mile an hour costs. The lines stop at the windiest day Wattson has learned from."],
    }));
  }
  const ways = heat.directions, clear = ways.filter((x) => x.clear && x.extra_kwh > 0).sort((a, b) => b.extra_kwh - a.extra_kwh);
  if (ways.length) out.push(h("section", { class: "card wide" }, h("h3", {}, "Does the wind's direction matter?"),
    h("p", { class: "says" }, clear.length ? `Wind from the ${COMPASS[clear[0].from]} takes the most: about ${num(clear[0].extra_kwh)} kWh a day more than its speed explains.` : "No direction clearly takes more gas than the others yet."),
    table({ head: ["Wind from the", "Days", "Average speed", "Gas beyond what was expected", "Sure?"], rows: ways.map((x) => [COMPASS[x.from], x.days, `${x.mph} mph`, `${x.extra_kwh > 0 ? "+" : x.extra_kwh < 0 ? "−" : ""}${num(Math.abs(x.extra_kwh), 1)} kWh a day`, x.clear ? "Yes" : "Not yet"]) }),
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, "Expected already allows for the temperature, wind speed and sunshine. A plus means days with wind from there took more gas than that, which can point to draughts on that side of the house."),
      h("p", {}, "\"Not yet\" means the difference could easily be chance. Direction isn't used in the forecast.")))));
  return out;
}

function forecastTab() {
  const H = data.history, o = H.outlook ?? {}, days = o.days ?? [], year = o.year;
  if (!days.length) return [intro("What the house should use next."), h("p", { class: "empty" }, "This needs four weeks of settled electricity costs, and a weather forecast.")];
  const week = H.insights.forecast_7_days;
  const parts = (list) => [["House electricity", C.house, "house_gbp"], ["Gas", C.gas, "gas_gbp"], ["Car", C.car, "car_gbp"], ["Standing charges", C.grey, "standing_gbp"]].map(([name, color, k]) => ({ name, color, values: list.map((d) => d[k]) }));
  const labels = days.map((d) => `${longDay(d.d)}${d.forecast ? "" : " (normal weather)"}`), short = days.map((d) => shortDay(d.d));
  const temps = [{ name: "Average", color: C.house, values: days.map((d) => d.temp) }, { name: "Coldest hour", color: C.gas, values: days.map((d) => d.low) }];
  const dear = days.reduce((m, d) => (d.gbp > m.gbp ? d : m));
  const dearest = year?.months.reduce((m, x) => (x.gbp > m.gbp ? x : m));
  const r = o.record;
  return [
    intro("What you should use and spend next, from how the house has behaved and the weather to come."),
    about("forecast"),
    tiles(
      tile("Tomorrow", gbp(days[0].gbp), `Likely ${gbp(days[0].lo, 0)} to ${gbp(days[0].hi, 0)}, at ${temp(days[0].temp)} outside`),
      week && tile("Next 7 days", gbp(week.value, 0), `${num(week.gas_kwh)} kWh of gas, ${num(week.electricity_kwh)} kWh of electricity`),
      year && tile("Next 12 whole months", gbp(year.gbp, 0), `${gbp(year.lo, 0)} if mild, ${gbp(year.hi, 0)} if cold`),
    ),
    grid(
      card({
        wide: true,
        title: `Cost for the next ${days.length} days`,
        says: `${longDay(dear.d)} looks the dearest, at about ${gbp(dear.gbp)}.`,
        keys: parts(days),
        draw: columns({ labels, short, series: parts(days), range: { lo: days.map((d) => d.lo), hi: days.map((d) => d.hi) }, yFmt: gbpAxis, fmt: gbp, xTicks: ticks(short, 14), total: true }),
        numbers: () => ({ head: ["Day", "Outside", "House", "Gas", "Car", "Cost", "Likely range"], rows: days.map((d, i) => [labels[i], temp(d.temp), kwh(d.house), kwh(d.gas), kwh(d.car), gbp(d.gbp), `${gbp(d.lo)} to ${gbp(d.hi)}`]) }),
        how: ["The thin bar on each column is the range eight days in ten should fall in. It covers days being different from each other, and the weather forecast being wrong further ahead.", `Gas follows ${o.heating ? "the temperature and the wind speed" : "the temperature"}, as your own past use does. House electricity follows the cold, the length of the evenings and whether it is a weekend. The car is its average over the last eight weeks, so it will be wrong on any one day and about right over a month.`],
      }),
      ...heatingCards(H, days),
      card({
        wide: true,
        title: "Temperature outside",
        says: "What the forecast above is based on.",
        keys: temps.map((x) => ({ ...x, line: true })),
        draw: lines({ labels, short, series: temps, yFmt: temp, xTicks: ticks(short, 14) }),
        numbers: numbersOf("Day", labels, temps, temp),
        how: [o.weather_service ? "From Open-Meteo, corrected for how your own weather station reads. It is usually good for five or six days and only a rough guide after ten." : "From Home Assistant's weather forecast, which covers about a week.", "Where the coldest hour is missing, the forecast has run out and the day uses what is normal for the time of year."],
      }),
      year ? card({
        wide: true,
        title: "Cost for the next 12 months",
        says: `${monthName(`${dearest.m}-01`)} is the dearest, at about ${gbp(dearest.gbp, 0)}. All at today's prices.`,
        keys: parts(year.months),
        draw: columns({ labels: year.months.map((m) => monthName(`${m.m}-01`)), series: parts(year.months), range: { lo: year.months.map((m) => m.lo), hi: year.months.map((m) => m.hi) }, yFmt: gbpAxis, fmt: (v) => gbp(v, 0), xTicks: ticks(year.months.map((m) => monthName(`${m.m}-01`)), 12), total: true }),
        numbers: () => ({ head: ["Month", "House", "Gas", "Car", "Cost", "Mild to cold year"], rows: year.months.map((m) => [monthName(`${m.m}-01`), `${num(m.house)} kWh`, `${num(m.gas)} kWh`, `${num(m.car)} kWh`, gbp(m.gbp, 0), `${gbp(m.lo, 0)} to ${gbp(m.hi, 0)}`]) }),
        how: [`Nobody can forecast the weather months ahead. Instead this replays the last ${year.years} years' weather on your house as it is now. The column is the average, and the thin bar runs from a mild year to a cold one.`, "It assumes today's prices and that you carry on as you are. A price change, a new appliance or someone moving in or out matters more than the weather."],
      }) : card({ wide: true, title: "Cost for the next 12 months", empty: "This needs the weather service turned on: house.weather_service in config.yaml." }),
      r ? h("section", { class: "card wide" }, h("h3", {}, "How good are these forecasts?"),
        h("p", { class: "says" }, "Wattson goes back and predicts each past month using only what came before it, then compares."),
        table({ head: ["", "Months tested", "Typically out by", "Latest month", "On a single day"], rows: [["Gas", r.gas], ["Gas, if it went by temperature alone", o.heating ? r.gas_by_temperature : null], ["House electricity", r.house]].filter(([, x]) => x).map(([n, x]) => [n, x.months_tested, `${x.typical_miss_percent}%`, `${x.latest_miss_percent > 0 ? "+" : ""}${x.latest_miss_percent}%`, `${num(x.typical_daily_miss_kwh ?? x.daily_miss_kwh, 1)} kWh`]) }),
        h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
          h("p", {}, "A plus means it predicted too much. These tests know what the weather turned out to be, so they measure how predictable your habits are. Real forecasts are a little worse, because the weather forecast can be wrong too."),
          h("p", {}, "Over a month, the ups and downs even out. A single day is much harder, so trust the week and month more than tomorrow.")))) : null,
    ),
  ];
}

const SETTLED_DAYS = 7; // a device measured for less than this isn't stretched to a year
// A device set to count while its sensor is offline, and offline now.
const assumed = (d) => d.watts == null && d.stays_on && d.category && d.usual;
const lastSeen = (d) => new Date(d.usual.seen).toLocaleDateString("en-GB", { day: "numeric", month: "long" });
const since = (d) => (d.used?.days ? (d.used.days >= 29 ? "30 days" : d.used.days >= 1 ? `${num(d.used.days)} day${Math.round(d.used.days) === 1 ? "" : "s"}` : "under a day") : null);

function devicesTab() {
  const list = data.devices?.devices ?? [];
  if (!data.devices) return [intro("Every device in the house."), h("p", { class: "empty" }, "Wattson looks for these once an hour. Check back shortly.")];
  const groups = new Map();
  for (const d of list) { const k = d.parent ?? d.device ?? d.entity; groups.set(k, [...(groups.get(k) ?? []), d]); }
  const costed = list.filter((d) => d.used?.gbp_per_year != null && d.used.kwh > 0 && d.used.days >= SETTLED_DAYS).sort((a, b) => b.used.gbp_per_year - a.used.gbp_per_year);
  const young = list.filter((d) => d.category && d.used && d.used.days < SETTLED_DAYS);
  return [
    intro("Everything in the house that uses electricity, in one place: what each plug measures, what Wattson learns from the meter, and your own estimates for the rest. Add an estimate for anything nothing measures, and say which plug it's on if a plug already measures it."),
    about("devices"),
    grid(
      inventoryCard(),
      estimatesCard(),
      list.length ? plugsCard([...groups.values()]) : h("section", { class: "card wide" }, h("h3", {}, "Plugs and sensors"), h("p", { class: "empty" }, "None found. A device appears here once Home Assistant has a power sensor for it, in W or kW.")),
      linkedCard(),
      sparePlugCard(),
    ),
    list.length ? h("h2", {}, "Over time") : null,
    list.length ? rangeRow() : null,
    grid(
      list.length ? deviceTrend() : null,
      roomsCard(list),
      costed.length ? card({
        wide: true,
        title: "What each device costs to run",
        says: `${deviceName(costed[0])} is the dearest, at about ${gbp(costed[0].used.gbp_per_year, 0)} a year.${young.length ? ` Measured for under ${SETTLED_DAYS} days, so not shown yet: ${young.map(deviceName).join(", ")}.` : ""}`,
        draw: bars({ fmt: (v) => `${gbp(v, 0)} a year`, items: costed.map((d) => ({ name: deviceName(d), value: d.used.gbp_per_year, color: d.category ? catColor(d.category) : "var(--other)" })) }),
        numbers: () => ({ head: ["Device", "Category", "Used in 30 days", "Cost", "A year at this rate", "In its quietest hours"], rows: costed.map((d) => [deviceName(d), d.category ? catName(d.category) : "Not separated", kwh(d.used.kwh), gbp(d.used.gbp), gbp(d.used.gbp_per_year, 0), d.used.idle_w != null ? watts(d.used.idle_w) : null]) }),
        how: `From Home Assistant's hourly record of the last 30 days, at the price you paid in each hour. A device needs ${SETTLED_DAYS} days of readings before it is stretched to a year.`,
      }) : null,
    ),
  ];
}

// Every device in one list: measured ones with what's on them, learned ones, and your estimates.
function inventoryCard() {
  const D = data.devices, H = data.history;
  const devs = D.devices ?? [];
  const lights = new Map([...(H.lights ?? []), ...(H.linked ?? [])].map((x) => [x.entity, x]));
  const names = new Map((D.switchables ?? []).map((x) => [x.entity, x.name]));
  const est = estimates().map((x, i) => ({ ...x, i }));
  const edit = (id) => h("button", { type: "button", class: "go", onclick: () => openEditor(id) }, "Edit");
  const yearOf = (v) => (v == null ? "" : `${gbp(v, 0)}`);
  const rows = [];
  const section = (title, note) => rows.push({ section: title, note });
  const estRow = (x, sub) => rows.push({ sub, what: x.name, room: x.room, cat: x.category ? catName(x.category) : sub ? "" : "Not separated", how: sub ? "Your estimate, inside the plug's figure" : "Your estimate", power: watts(x.watts), hours: x.hours >= 24 ? "All day" : `${num(x.hours, 1)} h`, year: sub ? "" : yearOf(perYear(x.watts, x.hours)), edit: edit(`est-${x.i}`) });
  const lightRow = (e, sub) => {
    const x = lights.get(e);
    rows.push({ sub, what: x?.name ?? names.get(e) ?? e, room: x?.room, cat: x?.counted_in ? catName(x.counted_in) : x ? catName("lighting") : "", how: !x ? (e.startsWith("switch.") ? "A socket the plug feeds" : "Not on yet") : x.source === "plug" ? "Learned from its plug" : x.watts > 0 ? lightSource(x) : "Still learning", power: x && x.watts > 0 ? wattsPm(x) : "", hours: x ? `${num(x.hours_per_day, 1)} h` : "", year: sub || !x ? "" : yearOf(x.gbp_per_year), edit: null });
  };

  const top = devs.filter((d) => !d.parent || !devs.some((x) => x.device === d.parent && !x.parent && x.category));
  section("Measured by a plug or its own sensor", "Exact. What's on a plug is part of its figure, so it isn't counted twice.");
  for (const d of top) {
    const n = d.used && d.used.days >= SETTLED_DAYS ? d.used.gbp_per_year : null;
    rows.push({ what: plugName(d), room: d.area, cat: d.category ? catName(d.category) : "Not separated", how: assumed(d) ? `Estimated from its average: offline since ${lastSeen(d)}` : d.category ? "Measured" : "Measured, not separated", power: assumed(d) ? `about ${watts(d.usual.watts)}` : d.watts == null ? "Offline" : watts(d.watts), hours: "", year: n != null ? yearOf(n) : since(d) ? `measured ${since(d)}` : "", edit: edit(`dev-${d.entity}`) });
    for (const e of d.feeds ?? []) lightRow(e, true);
    for (const x of est.filter((x) => x.on === d.entity)) estRow(x, true);
  }
  const learned = [...lights.values()].filter((x) => !x.plug);
  if (learned.length) {
    section("Learned from the whole-house meter", "Home Assistant says when each is on; Wattson learns what it draws from how the meter steps.");
    for (const x of learned) rows.push({ what: x.name, room: x.room, cat: catName(x.counted_in ?? "lighting"), how: x.watts > 0 ? (x.signal ? "Learned from the meter" : lightSource(x)) : "Still learning", power: x.watts > 0 ? wattsPm(x) : "", hours: `${num(x.hours_per_day, 1)} h`, year: x.watts > 0 ? yearOf(x.gbp_per_year) : "", edit: x.signal ? edit(`sig-${x.entity}`) : null });
  }
  const loose = est.filter((x) => !x.on);
  section("Your estimates", loose.length ? "Nothing measures these. They explain the part of the bill Wattson can't see; they don't change what it measures." : "None yet. Add one below for anything nothing measures.");
  for (const x of loose) estRow(x, false);

  const nMeasured = top.length, nLearned = learned.length, nEst = est.length;
  return h("section", { class: "card wide", id: "inventory" }, h("h3", {}, "Every device"),
    h("p", { class: "says" }, `${nMeasured + nLearned + nEst} things: ${nMeasured} measured, ${nLearned} learned from the meter and ${nEst} estimated by you${est.some((x) => x.on) ? `, ${est.filter((x) => x.on).length} of them on a measuring plug` : ""}.`),
    h("div", { class: "table-wrap whole" }, h("table", { class: "inventory" },
      h("thead", {}, h("tr", {}, ["What", "Room", "Counted in", "How it's known", "Power", "On a day", "A year", ""].map((x) => h("th", { scope: "col" }, x)))),
      h("tbody", {}, rows.map((r) => (r.section
        ? h("tr", { class: "section" }, h("th", { colspan: 8, scope: "rowgroup" }, r.section, h("small", {}, r.note)))
        : h("tr", { class: r.sub ? "sub" : null }, [r.what, r.room ?? "", r.cat, r.how, r.power, r.hours, r.year].map((x) => h("td", {}, x ?? "")), h("td", {}, r.edit ?? ""))))))),
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, "Power is what a measured device draws now, or what a learned or estimated thing draws while it's on. A year is at your average price; a device measured for less than a week shows how long it has been measured instead."),
      h("p", {}, "Edit takes you to where that thing is set up. Lights are named in Home Assistant, so change them there."))));
}

/** Scroll to an editor further down the page, opening it if it's folded away. */
function openEditor(id) {
  const el = document.getElementById(id);
  if (!el) return;
  for (let p = el; p; p = p.parentElement) if (p.tagName === "DETAILS") p.open = true;
  el.scrollIntoView({ behavior: "smooth", block: "center" });
  el.classList.add("flash");
  setTimeout(() => el.classList.remove("flash"), 1600);
  el.querySelector("input, select")?.focus({ preventScroll: true });
}

// Things nothing measures: a name, the watts while on, hours a day, room, category, and the plug it's on, if any.
function estimatesCard() {
  const D = data.devices;
  const plugs = (D.devices ?? []).map((d) => ({ entity: d.entity, name: plugName(d) }));
  const rooms = [...new Set([...(D.devices ?? []).map((d) => d.area), ...(D.switchables ?? []).map((x) => x.area), ...estimates().map((x) => x.room)].filter(Boolean))].sort();
  const cats = [...D.categories].map((c) => ({ ...c, text: c.label ?? catName(c.key) })).sort((a, b) => a.text.localeCompare(b.text));
  const status = h("p", { class: "saved", "aria-live": "polite" });
  const list = h("div", { class: "ests" });
  const roomList = h("datalist", { id: "rooms" }, rooms.map((r) => h("option", { value: r })));
  const rowOf = (x, i) => {
    const field = (label, el) => h("label", {}, h("span", {}, label), el);
    const name = h("input", { type: "text", maxLength: 40, value: x.name, placeholder: "For example: Fish tank", "data-k": "name" });
    const w = h("input", { type: "number", min: 0, max: 5000, step: 1, value: x.watts, "data-k": "watts" });
    const hours = h("input", { type: "number", min: 0, max: 24, step: 0.5, value: x.hours ?? 24, "data-k": "hours" });
    const room = h("input", { type: "text", maxLength: 40, value: x.room ?? "", list: "rooms", "data-k": "room" });
    const cat = h("select", { "data-k": "category" }, h("option", { value: "" }, "Not separated"), cats.map((c) => h("option", { value: c.key }, c.text)));
    cat.value = x.category ?? "";
    const on = h("select", { "data-k": "on" }, h("option", { value: "" }, "Not on a measuring plug"), plugs.map((p) => h("option", { value: p.entity }, p.name)));
    on.value = x.on ?? "";
    const year = h("p", { class: "year" });
    const show = () => { year.textContent = on.value ? `Part of ${plugs.find((p) => p.entity === on.value)?.name ?? "that plug"}'s figure` : `About ${gbp(perYear(+w.value || 0, Math.min(24, +hours.value || 0)), 0)} a year`; };
    show();
    const row = h("div", { class: "est", id: i == null ? null : `est-${i}` },
      field("What it is", name), field("Watts while on", w), field("Hours a day", hours), field("Room", room), field("Counted in", cat), field("On a measuring plug", on), year,
      h("button", { type: "button", class: "add", "aria-label": `Remove ${x.name || "this estimate"}`, onclick: () => { row.remove(); save(); } }, "Remove"));
    for (const el of [name, w, hours, room, cat, on]) el.onchange = () => { show(); save(); };
    return row;
  };
  list.append(...estimates().map(rowOf));
  async function save() {
    const rows = [...list.querySelectorAll(".est")].map((r) => {
      const v = (k) => r.querySelector(`[data-k=${k}]`).value;
      return { name: v("name").trim(), watts: Number(v("watts")), hours: Number(v("hours")), room: v("room").trim(), category: v("category") || null, on: v("on") || null };
    }).filter((x) => x.name);
    status.className = "saved";
    status.textContent = "Saving…";
    try {
      const r = await fetch("api/device", { method: "POST", headers: { "Content-Type": "application/json", "X-Wattson": "1" }, body: JSON.stringify({ estimates: rows }) });
      const answer = await r.json();
      if (!r.ok) throw new Error(answer.error);
      data.devices = answer;
      ui.savedEst = "Saved.";
      render();
    } catch (e) {
      status.classList.add("bad");
      status.textContent = e instanceof TypeError || e instanceof SyntaxError ? "Couldn't reach Wattson, so nothing was saved." : e.message;
    }
  }
  if (ui.savedEst) { status.textContent = ui.savedEst; ui.savedEst = null; }
  const all = estimates(), always = alwaysOnGuesses();
  return h("section", { class: "card wide", id: "estimates" }, h("h3", {}, "Your estimates"),
    h("p", { class: "says" }, all.length ? `${all.length} estimate${all.length === 1 ? "" : "s"}. ${always.length} on all day and not on a plug make up ${watts(guessW())} of the baseload; ${all.filter((x) => x.on).length} are on a measuring plug, so they only say what makes up its figure.` : "Add anything nothing measures: a fish tank, the router, a heated airer. Say roughly what it draws and for how long."),
    roomList, list,
    h("div", { class: "row" }, h("button", { type: "button", class: "add", onclick: () => { list.append(rowOf({ name: "", watts: 0, hours: 24 })); list.lastChild.querySelector("input").focus(); } }, "Add an estimate")),
    status,
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How this works"),
      h("p", {}, "Watts while on is what it draws when it's on; Hours a day is how long that is, 24 for something always on. A plug's label, the manual or a quick search usually gives the watts."),
      h("p", {}, "If it's plugged into something Wattson already measures, such as an office plug or the UPS, choose that plug. It's then part of that plug's reading: shown under it, and never counted again."),
      h("p", {}, "The rest are estimates of what the meter sees but nothing names. Those on all day split up the baseload. Part-time ones are listed with their cost but don't change any chart. Once a plug measures something, remove its estimate."))));
}

// Every plug and sensor, grouped by device, with its category and what it feeds.
function plugsCard(groups) {
  return h("section", { class: "card wide", id: "plugs" }, h("h3", {}, "Plugs and sensors"),
    h("p", { class: "says" }, "Say what each one is and choose its category: Wattson then takes it out of the guesswork and counts it exactly."),
    groups.map((members) => {
      const first = members[0], strip = members.length > 1 || first.parent;
      const meta = [first.area, first.model, strip ? `${members.filter((d) => d.parent).length || members.length} sockets` : null].filter(Boolean).join(" · ");
      // A lone plug is one row; a strip gets a heading over its sockets.
      return h("div", { class: "group" }, strip ? h("h4", {}, first.group, h("small", {}, meta)) : null,
        members.map((d) => deviceRow(d, strip && !d.parent && members.some((x) => x.parent), strip ? null : meta)));
    }),
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How this works"),
      h("p", {}, "A device with a category is measured, so Wattson subtracts it before working out the rest. That makes the other categories more accurate too: most of what you separate here comes out of Background and Always-on."),
      h("p", {}, "Changes count from the next reading, within about five minutes. Days already recorded stay as they were. Each category you add also gets its own power, energy and cost sensors in Home Assistant."),
      h("p", {}, "For a power strip, give each socket its own category, or the whole strip one, but not both: its total already includes the sockets. A device left as Not separated is still in your bill, just not shown on its own."),
      h("p", {}, "A device whose sensor goes offline counts as using nothing. For one that is still running then, such as a fridge that loses its connection, tick that it stays on, and Wattson uses the average of what it has reported until it is back. Don't tick it for something that is off when it is offline."),
      h("p", {}, "A UPS counts everything plugged into it. If one of those things also has its own smart plug, give only one of them a category, or it is counted twice."))));
}

// Everything Wattson can put a room to: devices that measure themselves, and lights, from Home Assistant's areas.
function roomsCard(list) {
  const lights = data.history?.lights ?? [];
  const rooms = new Map();
  const at = (r) => rooms.get(r) ?? rooms.set(r, { devices: [], lights: [], guesses: [] }).get(r);
  for (const d of list) if (d.area && !d.parent) at(d.area).devices.push(d);
  for (const x of lights) if (x.room) at(x.room).lights.push(x);
  for (const x of estimates()) if (x.room && !x.on) at(x.room).guesses.push(x);
  if (!rooms.size) return null;
  const settled = (d) => d.used?.gbp_per_year != null && d.used.days >= SETTLED_DAYS;
  const all = [...rooms].map(([room, r]) => {
    const now = r.devices.filter((d) => d.watts != null);
    const year = sum(r.devices.filter(settled).map((d) => d.used.gbp_per_year)) + sum(r.lights.filter((x) => !x.counted_in).map((x) => x.gbp_per_year ?? 0)) + sum(r.guesses.map((x) => perYear(x.watts, x.hours)));
    return { room, r, now: now.length ? sum(now.map((d) => d.watts)) : null, year, young: r.devices.some((d) => !settled(d)) };
  }).sort((a, b) => b.year - a.year);
  const rows = all.filter((x) => x.year >= 0.5), waiting = all.filter((x) => x.year < 0.5).map((x) => x.room);
  if (!rows.length) return card({ wide: true, title: "By room", empty: `Rooms show once their plugs have ${SETTLED_DAYS} days of readings.` });
  return card({
    wide: true,
    title: "By room",
    says: `${rows[0].room} costs the most to run, about ${gbp(rows[0].year, 0)} a year.${waiting.length ? ` Too new to tell yet: ${waiting.join(", ")}.` : ""}`,
    draw: bars({ fmt: (v) => `${gbp(v, 0)} a year`, items: rows.map((x) => ({ name: x.room, value: x.year, color: "var(--c4)" })) }),
    numbers: () => ({ head: ["Room", "Measured devices", "Using now", "Lights", "Your estimates", "A year at this rate"], rows: all.map((x) => [x.room, x.r.devices.map((d) => `${deviceName(d)}${settled(d) ? "" : " (too new)"}`).join(", "), x.now == null ? "" : watts(x.now), x.r.lights.map((l) => l.name).join(", "), x.r.guesses.map((g) => g.name).join(", "), gbp(x.year, 0)]) }),
    how: ["Rooms are Home Assistant's areas, and the rooms you give your estimates. Set them there and they show here within the hour.", `A room's cost is its measured devices plus its smart lights and your estimates. A device needs ${SETTLED_DAYS} days of readings before it counts, so a new plug doesn't look free. A light on a plug in another room counts where the plug is, so it isn't counted twice.`, "Only what Wattson can see room by room is here: the rest of your bill has no room."],
  });
}

const NEW = "+new";

function deviceRow(d, whole, meta) {
  const status = h("p", { class: "saved", "aria-live": "polite" });
  const name = h("input", { type: "text", maxLength: 40, value: d.called, placeholder: whole ? "The whole strip" : "For example: TV", onchange: () => save() });
  const cats = [...data.devices.categories].map((c) => ({ ...c, text: c.label ?? catName(c.key) })).sort((a, b) => a.text.localeCompare(b.text));
  const pick = h("select", { onchange: () => { adding.hidden = pick.value !== NEW; if (pick.value === NEW) fresh.focus(); else save(); } },
    h("option", { value: "" }, "Not separated"), cats.map((c) => h("option", { value: c.key }, c.text)), h("option", { value: NEW }, "New category…"));
  pick.value = d.category ?? "";
  const fresh = h("input", { type: "text", maxLength: 40, onkeydown: (e) => { if (e.key === "Enter") add(); } });
  const add = () => { if (fresh.value.trim()) save(fresh.value.trim()); else fresh.focus(); };
  const adding = h("div", { class: "new", hidden: true }, h("label", {}, "Name of the new category", fresh), h("button", { type: "button", class: "add", onclick: add }, "Add"));

  async function save(created) {
    status.className = "saved";
    status.textContent = "Saving…";
    const body = { entity: d.entity, name: name.value, feeds: [...ticks.querySelectorAll("input:checked")].map((x) => x.value), ...(stays && stays.checked !== Boolean(d.stays_on) ? { stays_on: stays.checked } : {}), ...(created ? { new_category: created } : { category: pick.value === NEW ? d.category : pick.value || null }) };
    try {
      const r = await fetch("api/device", { method: "POST", headers: { "Content-Type": "application/json", "X-Wattson": "1" }, body: JSON.stringify(body) });
      const answer = await r.json();
      if (!r.ok) throw new Error(answer.error);
      data.devices = answer;
      Object.assign(d, answer.devices.find((x) => x.entity === d.entity));
      ui.saved = d.entity;
      render();
    } catch (e) {
      status.classList.add("bad");
      status.textContent = e instanceof TypeError || e instanceof SyntaxError ? "Couldn't reach Wattson, so nothing was saved." : e.message;
      pick.value = d.category ?? "";
      if (stays) stays.checked = Boolean(d.stays_on);
      adding.hidden = true;
    }
  }
  if (ui.saved === d.entity) {
    ui.saved = null;
    status.textContent = d.category ? `Saved. It counts as ${catName(d.category)} from the next reading.` : "Saved. It isn't shown on its own.";
    setTimeout(() => pick.focus({ preventScroll: true }));
  }
  const ticks = feedsPicker(d, () => save());
  const stays = d.category && (d.usual || d.stays_on) ? h("input", { type: "checkbox", checked: d.stays_on ? true : null, onchange: () => save() }) : null;
  const now = assumed(d) ? `Offline since ${lastSeen(d)}, so counted at its average, about ${watts(d.usual.watts)}` : d.watts == null ? "Offline" : `${watts(d.watts)} now`;
  const used = d.used ? `${kwh(d.used.kwh)} and ${gbp(d.used.gbp)} in ${d.used.days >= 29 ? "30 days" : d.used.days >= 1 ? `${num(d.used.days)} day${Math.round(d.used.days) === 1 ? "" : "s"}` : "under a day"}` : "No history yet";
  return h("div", { class: "device", id: `dev-${d.entity}` },
    h("div", { class: "what" }, h("b", {}, whole ? `${d.label}: the whole strip` : d.label), meta ? h("p", {}, meta) : null, h("p", {}, `${now}. ${used}.${d.from_config ? " Set in config.yaml." : ""}${d.full_w ? ` The UPS reports how loaded it is, as a share of its ${num(d.full_w)} W rating, so this goes up in steps of about ${num(d.full_w / 100)} W.` : ""}`)),
    h("label", {}, whole ? "What it's for" : "What it is", name), h("label", {}, "Category", pick), adding,
    stays ? h("div", { class: "feeds" }, h("label", { class: "tick" }, stays, `It stays on when its sensor is offline: count it at its average (${watts(d.usual.watts)}) then`)) : null, ticks, status);
}

// Lights and sockets this device feeds. They are counted in its reading, so Wattson learns their wattage there
// and doesn't take them out of the meter a second time.
function feedsPicker(d, save) {
  const all = data.devices.switchables ?? [];
  const elsewhere = new Map((data.devices.devices ?? []).filter((x) => x.entity !== d.entity).flatMap((x) => (x.feeds ?? []).map((e) => [e, deviceName(x)])));
  const mine = new Set(d.feeds ?? []);
  const rooms = new Map();
  for (const x of all) rooms.set(x.area ?? "No room", [...(rooms.get(x.area ?? "No room") ?? []), x]);
  const open = mine.size > 0;
  const box = h("details", { class: "feeds", ...(open ? { open: true } : {}) },
    h("summary", {}, mine.size ? `Feeds ${mine.size} light${mine.size === 1 ? "" : "s"} or socket${mine.size === 1 ? "" : "s"}` : "What it feeds"),
    !d.category ? h("p", {}, "Give it a category first: only a device that's separated is measured.") : null,
    !all.length ? h("p", {}, "No lights or sockets found yet.") : null,
    [...rooms].map(([room, xs]) => h("fieldset", {}, h("legend", {}, room),
      xs.map((x) => h("label", { class: "tick" },
        h("input", { type: "checkbox", value: x.entity, ...(mine.has(x.entity) ? { checked: true } : {}), ...(elsewhere.has(x.entity) || !d.category ? { disabled: true } : {}), onchange: save }),
        elsewhere.has(x.entity) ? `${x.name} (on ${elsewhere.get(x.entity)})` : x.name)))),
    h("p", {}, "Tick what's plugged in here. Wattson then learns their wattage from this plug, which sees nothing else, and counts them only once, in this device's category."));
  return box;
}

// Where a spare measuring plug would do most good: devices already measured but not separated cost nothing to fix;
// after that, the dearest things Wattson only estimates.
/** A table of sentences, set left like text rather than right like numbers. */
const words = (t) => { t.querySelector("table")?.classList.add("words"); return t; };

function sparePlugCard() {
  const p = data.history?.average_p ?? 30;
  const year = (w) => (w * 8.766 * p) / 100;
  const ideas = [];
  for (const d of data.devices?.devices ?? []) {
    const whole = (data.devices.devices ?? []).find((x) => x.device === d.parent && !x.parent);
    if (!d.category && !whole?.category && (d.watts ?? 0) > 2) ideas.push({ what: deviceName(d), why: `Already measured, at ${watts(d.watts)} now, but not separated. Give it a category below: no plug needed.`, gbp: year(d.watts), first: true });
  }
  for (const x of data.history?.linked ?? []) {
    if (x.watts > 0) ideas.push({ what: x.name, why: `Learned from the meter at ${wattsPm(x)}. A plug would measure it exactly, and what else is on the same socket.`, gbp: x.gbp_per_year });
  }
  for (const x of estimates().filter((x) => !x.on)) {
    if (x.watts * x.hours >= 240) ideas.push({ what: x.name, why: `Your estimate of ${watts(x.watts)}${x.hours >= 24 ? " around the clock" : ` for ${num(x.hours, 1)} hours a day`}. A plug for a week would settle it.`, gbp: perYear(x.watts, x.hours) });
  }
  ideas.sort((a, b) => (b.first ?? false) - (a.first ?? false) || b.gbp - a.gbp);
  const U = data.history?.unexplained?.weekdays;
  const evening = U ? avg((U.background ?? []).slice(17, 22).map((b, i) => (b == null ? null : b + (U.unidentified?.[17 + i] ?? 0)))) : null;
  if (!ideas.length && evening == null) return null;
  return h("section", { class: "card wide" }, h("h3", {}, "Where a spare plug would help most"),
    h("p", { class: "says" }, evening != null ? `On weekday evenings about ${watts(Math.round(evening))} is used that nothing explains. Things on in the evening that no plug measures are the best place for a spare one: a TV and what's around it, a games console, a heater.` : "The dearest things Wattson can only estimate."),
    ideas.length ? words(table({ head: ["What", "Why", "Worth about"], rows: ideas.slice(0, 6).map((x) => [x.what, x.why, `${gbp(x.gbp, 0)} a year`]) })) : null,
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, "A measuring plug turns an estimate into an exact figure, and takes that thing out of the guesswork, which makes everything else more accurate too."),
      h("p", {}, "A plug can move: leave it on one thing for a week, note what it uses, then move it on and change its name and category here to match. Something wired in, such as an oven, hob or underfloor heating, can't go on a plug."))));
}

// Things that only say when they are on: a TV, a games console, a computer on the network. Wattson learns what
// each draws from the meter when it switches, and counts that in the category chosen here.
function linkedCard() {
  const D = data.devices, linked = D.signals ?? [], choices = D.signal_choices ?? [];
  const learned = new Map((data.history?.linked ?? []).map((x) => [x.entity, x]));
  const named = new Map(choices.map((x) => [x.entity, x]));
  const cats = [...D.categories].map((c) => ({ ...c, text: c.label ?? catName(c.key) })).sort((a, b) => a.text.localeCompare(b.text));
  const status = h("p", { class: "saved", "aria-live": "polite" });
  const catPick = (value, onchange, none) => {
    const pick = h("select", { onchange }, h("option", { value: "" }, none), cats.map((c) => h("option", { value: c.key }, c.text)), h("option", { value: NEW }, "New category…"));
    pick.value = value ?? "";
    return pick;
  };
  async function send(body, done) {
    status.className = "saved";
    status.textContent = "Saving…";
    try {
      const r = await fetch("api/device", { method: "POST", headers: { "Content-Type": "application/json", "X-Wattson": "1" }, body: JSON.stringify(body) });
      const answer = await r.json();
      if (!r.ok) throw new Error(answer.error);
      data.devices = answer;
      ui.savedLink = done;
      render();
    } catch (e) {
      status.classList.add("bad");
      status.textContent = e instanceof TypeError || e instanceof SyntaxError ? "Couldn't reach Wattson, so nothing was saved." : e.message;
    }
  }
  const category = (pick, fresh) => (pick.value === NEW ? { new_category: fresh.value.trim() } : { category: pick.value || null });
  const rows = linked.map((x) => {
    const fresh = h("input", { type: "text", maxLength: 40, placeholder: "Name of the new category", hidden: true, onchange: () => save() });
    const name = h("input", { type: "text", maxLength: 40, value: x.name, placeholder: named.get(x.entity)?.name ?? x.entity, onchange: () => save() });
    const pick = catPick(x.category, () => { fresh.hidden = pick.value !== NEW; if (pick.value === NEW) fresh.focus(); else save(); }, "Not linked");
    const save = () => { if (pick.value !== NEW || fresh.value.trim()) send({ signal: x.entity, name: name.value, ...category(pick, fresh) }, pick.value ? "Saved. It counts from the next reading." : "Unlinked."); };
    const l = learned.get(x.entity);
    const said = l?.source === "learned" && l.watts > 0 ? `About ${wattsPm(l)} while on, learned from the meter over ${l.n ?? "a few"} switchings. On ${num(l.hours_per_day, 1)} hours a day.` : "Still learning: it needs to switch on and off a few times while the house is quiet.";
    const where = named.get(x.entity);
    return h("div", { class: "device", id: `sig-${x.entity}` },
      h("div", { class: "what" }, h("b", {}, where?.name ?? x.entity), h("p", {}, [where?.kind, where?.area, said].filter(Boolean).join(" · "))),
      h("label", {}, "What it is", name), h("label", {}, "Counted in", pick), fresh);
  });
  const free = choices.filter((x) => !linked.some((y) => y.entity === x.entity));
  const kinds = new Map();
  for (const x of free) kinds.set(x.kind, [...(kinds.get(x.kind) ?? []), x]);
  const which = h("select", {}, h("option", { value: "" }, "Choose…"), [...kinds].map(([k, xs]) => h("optgroup", { label: k }, xs.map((x) => h("option", { value: x.entity }, x.area ? `${x.name} (${x.area})` : x.name)))));
  const fresh = h("input", { type: "text", maxLength: 40, placeholder: "Name of the new category", hidden: true });
  const pick = catPick("", () => { fresh.hidden = pick.value !== NEW; if (pick.value === NEW) fresh.focus(); }, "Choose…");
  const link = () => {
    if (!which.value) return which.focus();
    if (!pick.value || (pick.value === NEW && !fresh.value.trim())) return (pick.value === NEW ? fresh : pick).focus();
    send({ signal: which.value, ...category(pick, fresh) }, "Linked. Wattson starts learning it from the next reading.");
  };
  if (ui.savedLink) { status.textContent = ui.savedLink; ui.savedLink = null; }
  return h("section", { class: "card wide" }, h("h3", {}, "Things that say when they're on"),
    h("p", { class: "says" }, linked.length ? `${linked.length} linked. Each one's power is learned from the whole-house meter, so it's an estimate.` : "A TV, games console or computer that Home Assistant can see but nothing measures. Link one, and Wattson learns what it draws from the meter each time it switches, and takes that out of Background."),
    rows,
    free.length ? h("div", { class: "device link" }, h("div", { class: "what" }, h("b", {}, "Link another")),
      h("label", {}, "What tells Home Assistant it's on", which), h("label", {}, "Counted in", pick), fresh,
      h("button", { type: "button", class: "add", onclick: link }, "Link")) : h("p", { class: "empty" }, "Nothing else in Home Assistant can say when it's on."),
    status,
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How this works"),
      h("p", {}, "A TV counts as on while it's playing, paused or on its home screen. A computer counts as on while it's connected to your network, and a heating sensor while it says it's heating."),
      h("p", {}, "Each time one switches, Wattson notes how much the meter stepped. After a few switchings it works out each one's share, the same way it learns your lights. Until then nothing is taken out for it."),
      h("p", {}, "Computers show here once Home Assistant tracks them on your network. The router's trackers start turned off: turn on the ones for your computers in Home Assistant under the router's entities. A router notices a computer a minute or two late, so these are rougher than a TV."),
      h("p", {}, "Put them in a category of their own, such as Gaming, so the chart can show them striped as worked out. A category that also has a measured plug is drawn solid."))));
}

/** A learned wattage with how far out it could be, such as "60 W ± 4". */
const wattsPm = (x) => (x.pm != null && x.pm >= 1 ? `${watts(x.watts)} ± ${num(x.pm)}` : watts(x.watts));

const SOURCES = { learned: "Learned from the meter", set: "Set by you", assumed: "Assumed", plug: "Measured by its plug" };
const lightSource = (x) => x.source === "plug" && x.plug ? `Measured by ${x.plug}` : SOURCES[x.source];

/**
 * Lights with names you can tell apart, and a note on those that always switch together: the meter only sees them
 * as one step, so each gets an equal share and the split between them is a guess.
 */
function namedLights(xs) {
  const count = new Map(), seen = new Map(), together = new Map();
  for (const x of xs) count.set(x.name, (count.get(x.name) ?? 0) + 1);
  const key = (x) => `${x.source}|${x.watts}|${x.hours_per_day}`;
  for (const x of xs) if (x.source === "learned") together.set(key(x), (together.get(key(x)) ?? 0) + 1);
  return xs.map((x) => {
    const n = (seen.get(x.name) ?? 0) + 1;
    seen.set(x.name, n);
    const shared = x.source === "learned" ? together.get(key(x)) - 1 : 0;
    return { ...x, name: count.get(x.name) > 1 ? `${x.name} (${n})` : x.name, shared };
  });
}

function appliancesTab() {
  const H = data.history, lights = namedLights(H.lights ?? []), list = H.appliances ?? [];
  const total = sum(lights.map((x) => x.gbp_per_year));
  return [
    intro("What single things use: each smart light, and appliances that report to Home Assistant."),
    about("appliances"),
    grid(
      h("section", { class: "card wide" }, h("h3", {}, "What each light costs"),
        h("p", { class: "says" }, lights.length ? `About ${gbp(total, 0)} a year for lights Home Assistant controls, going by ${lights[0].days} day${lights[0].days === 1 ? "" : "s"} of use.` : "No lights have been on since Wattson began counting."),
        lights.length ? bars({ fmt: (v) => `${gbp(v)} a year`, items: lights.map((x) => ({ name: x.name, value: x.gbp_per_year, color: "var(--c4)" })) })() : null,
        lights.length ? table({ head: ["Light", "Room", "On each day", "Wattage", "Where that comes from", "Used so far", "Counted in"], rows: lights.map((x) => [x.name, x.room ?? "", `${num(x.hours_per_day, 1)} hours`, x.shared ? `${wattsPm(x)}, shared` : wattsPm(x), x.shared ? `${lightSource(x)}: switches with ${x.shared} other${x.shared === 1 ? "" : "s"}, so they split one figure` : lightSource(x), `${num(x.kwh, 2)} kWh`, catName(x.counted_in ?? "lighting")]) }) : null,
        h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
          h("p", {}, "The hours are exact, from Home Assistant. The wattage is an estimate: each time a light switches, the whole-house meter steps by a few watts, and after at least four switchings Wattson works out each light's share."),
          h("p", {}, "Lights that always switch together share the step equally, so their total is right even if the split isn't. A light that hasn't switched enough uses an assumed wattage until then. Dimmed lights use less than shown. Costs are at the full rate."),
          h("p", {}, "A light ticked against a smart plug on the Devices tab is measured by that plug instead, which is far more exact, and counts in the plug's category rather than Lighting."),
          h("p", {}, "Only lights Home Assistant knows about are here. Ordinary bulbs on wall switches are part of the background.")))),
      linkedUse(),
      meterCheck(lights),
      ...list.flatMap(applianceCards),
    ),
  ];
}

// Lights a plug measures are also learned from the meter as if there were no plug. How close that gets says how far
// to trust the meter's figure for the things nothing measures.
function meterCheck(lights) {
  const xs = lights.filter((x) => x.source === "plug" && x.meter_watts != null);
  if (!xs.length) return null;
  const miss = xs.map((x) => Math.abs(x.meter_watts - x.watts));
  const typical = [...miss].sort((a, b) => a - b)[Math.floor(miss.length / 2)];
  return h("section", { class: "card wide" }, h("h3", {}, "How good is learning from the meter?"),
    h("p", { class: "says" }, `For the ${xs.length} light${xs.length === 1 ? "" : "s"} a plug measures, the meter on its own comes within about ${watts(Math.round(typical))} of the plug.`),
    table({ head: ["Light", "Measured by its plug", "Learned from the meter alone", "Out by"], rows: xs.map((x, i) => [x.name, wattsPm(x), watts(x.meter_watts), watts(Math.round(miss[i]))]) }),
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, "A plug sees only what's plugged into it, so its figure is close to exact. Wattson also works each of these lights out from the whole-house meter, as it has to for a TV or computer that nothing measures, and compares the two."),
      h("p", {}, "If the meter's figures are close here, the ones it learns for linked things can be trusted to about the same. Small lights are hardest: a few watts get lost among everything else switching."))));
}

function linkedUse() {
  const xs = data.history?.linked ?? [];
  if (!xs.length) return null;
  const known = xs.filter((x) => x.watts > 0), learning = xs.filter((x) => !(x.watts > 0));
  return h("section", { class: "card wide" }, h("h3", {}, "Things that say when they're on"),
    h("p", { class: "says" }, [known.length ? `About ${gbp(sum(known.map((x) => x.gbp_per_year)), 0)} a year for the ${known.length} learned so far.` : null, learning.length ? `Still learning ${learning.map((x) => x.name).join(", ")}: each needs to switch on and off a few times while the house is quiet.` : null].filter(Boolean).join(" ")),
    known.length ? bars({ fmt: (v) => `${gbp(v)} a year`, items: known.map((x) => ({ name: x.name, value: x.gbp_per_year, color: catColor(x.counted_in) })) })() : null,
    table({ head: ["What", "Counted in", "On each day", "While on", "Where that comes from", "Used so far"], rows: xs.map((x) => [x.name, catName(x.counted_in), `${num(x.hours_per_day, 1)} hours`, x.watts > 0 ? wattsPm(x) : "Still learning", x.source === "learned" ? "Learned from the meter" : "Not learned yet", x.watts > 0 ? `${num(x.kwh, 2)} kWh` : "–"]) }),
    h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
      h("p", {}, "The hours are exact, from Home Assistant. The power is learned from how much the whole-house meter steps when each one switches, so it's an estimate. Costs are at the full rate."))));
}

function applianceCards(a) {
  const runs = [...a.runs].reverse(), months = a.months.slice(-14);
  const labels = months.map((m) => monthName(`${m.m}-01`));
  const chart = (title, key, color, fmt, how) => card({
    title, how,
    empty: months.some((m) => m[key] > 0) ? null : "Nothing reported yet.",
    draw: columns({ labels, series: [{ name: title, color, values: months.map((m) => m[key]) }], yFmt: (v) => num(v, v % 1 ? 1 : 0), fmt, xTicks: ticks(labels, 7) }),
    numbers: () => ({ head: ["Month", title], rows: months.map((m, i) => [labels[i], fmt(m[key])]).reverse() }),
  });
  const length = (r) => `${num((new Date(r.end) - new Date(r.start)) / 6e4)} min`;
  return [
    h("section", { class: "card wide" }, h("h3", {}, `${a.name}: each run`),
      h("p", { class: "says" }, runs.length ? "From when the appliance itself says it is running." : "No runs recorded yet. They appear as the appliance reports them."),
      runs.length ? table({ head: ["Started", "Took", "It reported", "Water", "Cost", "Meter check, at most"], rows: runs.map((r) => [clock(r.start, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }), length(r), r.kwh != null ? `${num(r.kwh, 1)} kWh` : null, r.litres != null ? `${num(r.litres)} litres` : null, r.kwh != null ? gbp((r.kwh * r.pence) / 100) : null, r.meter_kwh != null && r.meter_kwh >= (r.kwh ?? 0) ? `${num(r.meter_kwh, 1)} kWh` : null]) }) : null,
      h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
        h("p", {}, "Energy and cost are what the appliance reports, often only to the nearest 0.1 kWh. A cold wash really is that cheap; a hot one takes 1 kWh or more."),
        h("p", {}, "The last column is a check from your own meter: how much more the whole house used during the run than just before and after it. Anything else that came on is in there too, so it is a ceiling. If it is often far above what the appliance reports, the appliance is under-counting. A dash means the house was too busy, or the day wasn't recorded in detail.")))),
    chart(`${a.name}: energy each month`, "kwh", C.house, (v) => `${num(v, 1)} kWh`, "Added up from Home Assistant's hourly record. Jumps too big to be real are left out, such as when the counter catches up after being offline, so a month can be a little low."),
    chart(`${a.name}: water each month`, "litres", C.car, (v) => `${num(v)} litres`, "As reported by the appliance. Gaps where it was offline show as low months."),
  ];
}

function savings() {
  const H = data.history, t = H.tariff;
  const days = H.days.filter((d) => d.e?.gbp != null);
  if (days.length < 28) return [intro("Try out changes against your own use."), h("p", { class: "empty" }, "This needs four weeks of settled costs.")];
  const full = H.full_price.kwh, fullGbp = H.full_price.gbp;
  const { house_kwh: houseKwh, house_gbp: houseGbp, all_kwh: allKwh, all_gbp: allGbp } = H.full_price;
  const thermostat = H.insights.thermostat_saving?.value ?? null;
  const gap = fullGbp / full - t.cheap_p / 100;
  const size = H.battery.find((b) => b.kwh === tryOut.battery);

  const slider = (label, key, min, max, step, show, after) => {
    const out = h("output", {}, show(tryOut[key]));
    return h("label", {}, h("span", {}, label), h("input", { type: "range", min, max, step, value: tryOut[key], oninput: (e) => { tryOut[key] = +e.target.value; out.textContent = show(tryOut[key]); after(); } }), out);
  };
  const tryCard = (title, control, work, how) => {
    const result = h("p", { class: "result" }), note = h("p", { class: "says" });
    const update = () => { [result.textContent, note.textContent] = work(); };
    update();
    return h("section", { class: "card" }, h("h3", {}, title), result, note, h("div", { class: "try" }, control(update)),
      h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How this is worked out"), [how].flat().map((p) => h("p", {}, p)))));
  };
  return [
    intro(`Try out changes against what your house really did. Each uses today's prices and is scaled to a year from the ${days.length} days with costs, so seasons not covered yet can move the answer.`),
    about("savings"),
    grid(
      tryCard("Run more overnight", (u) => slider("Share of full-price use moved", "move", 0, 50, 1, (v) => `${v}%`, u),
        () => [`Saves about ${gbp((full * tryOut.move) / 100 * gap, 0)} a year`, `That means moving ${num((full * tryOut.move) / 100 / 365, 1)} kWh a day. A hot wash or a dishwasher run is about 1 kWh; a tumble dryer is 2 to 4.`],
        "Each kWh moved goes from the full rate to the cheap rate. The car is left out, as it already charges cheaply. Cooking and lighting can't really move, so beyond about a quarter is hard without a battery."),
      thermostat != null && tryCard("Turn the heating down", (u) => slider("Lower the thermostat by", "degrees", 0, 3, 0.5, (v) => `${v} °C`, u),
        () => [`Saves about ${gbp(thermostat * tryOut.degrees, 0)} a year`, "From how your gas use follows the temperature outside."],
        ["Lowering the inside by 1 °C has the same effect as the outside being 1 °C warmer on every day the heating runs.", "It assumes the whole house is lowered, all day. Two or three degrees is a long way to stretch the sums."]),
      H.battery.length ? card({
        title: "Add a home battery",
        says: size ? `A ${size.kwh} kWh battery would save about ${gbp(size.gbp_per_year, 0)} a year, covering ${num(size.used_per_day_kwh, 1)} kWh a day.` : null,
        draw: columns({ labels: H.battery.map((b) => `${b.kwh} kWh battery`), series: [{ name: "Saved a year", color: C.house, values: H.battery.map((b) => b.gbp_per_year) }], yFmt: gbpAxis, fmt: (v) => gbp(v, 0), xTicks: H.battery.map((b, i) => ({ i, label: `${b.kwh} kWh` })) }),
        numbers: () => ({ head: ["Size", "Saved a year", "Used a day"], rows: H.battery.map((b) => [`${b.kwh} kWh`, gbp(b.gbp_per_year, 0), kwh(b.used_per_day_kwh)]) }),
        how: ["Replays your real half hours with a battery that fills at the cheap rate and runs the house at the full rate, at up to 3.6 kW, losing a tenth on the way.", "Savings level off once the battery covers most of a day. Divide the installed price by the yearly saving to see how long it takes to pay back. It leaves out wear, solar and selling back to the grid.", "Running more overnight and a battery save the same money twice, so don't add them together.", "Treat it as the most you could save: it lets the battery empty completely, and refill in any cheap half hour, including Octopus's daytime car-charging slots, so it can cover more than its size in a day. Those slots aren't promised, and a real battery keeps some charge back."],
      }) : null,
      H.outlook?.solar?.length ? tryCard("Put solar panels on the roof", (u) => [
        slider("Size", "solar", 2, 6, 1, (v) => `${v} kWp`, u), slider("Price for what you sell", "sell", 0, 30, 1, (v) => `${v}p`, u)],
      () => { const x = H.outlook.solar.find((p) => p.kwp === tryOut.solar); return [`Worth about ${gbp(x.saved_gbp + (x.exported_kwh * tryOut.sell) / 100, 0)} a year`, `It would make ${num(x.made_kwh)} kWh: ${num(x.used_kwh)} used in the house, saving ${gbp(x.saved_gbp, 0)}, and ${num(x.exported_kwh)} sold for ${gbp((x.exported_kwh * tryOut.sell) / 100, 0)}.`]; },
      ["Takes the sunshine in each hour of the last year near you, and what the house used in that same hour, car left out. Savings are at the rate you would have paid.", "It assumes an unshaded roof facing roughly south. East or west makes about a fifth less; shade can halve it. A typical panel is about 0.45 kWp, so 4 kWp is nine panels.", "A battery would catch some of what is sold, so solar and battery savings overlap a little. Divide the installed price by the yearly figure to see how long it takes to pay back."]) : null,
      tryCard("Switch to a flat tariff", (u) => slider("Price at all hours", "flat", 15, 40, 0.5, (v) => `${num(v, 1)}p`, u),
        () => { const diff = (allKwh * tryOut.flat) / 100 - allGbp; return [diff > 0 ? `Costs about ${gbp(diff, 0)} a year more` : `Saves about ${gbp(-diff, 0)} a year`, `You pay ${num((100 * allGbp) / allKwh, 1)}p per kWh on average now, car included. The house alone averages ${num((100 * houseGbp) / houseKwh, 1)}p.`]; },
        "Takes the same electricity at one price all day. The price is an example: put in a real offer. Standing charges are left out, so compare those separately."),
    ),
  ];
}

function carbon() {
  const H = data.history, c = H.insights.cleanest_hour;
  const days = inRange("co2").filter((d) => d.co2.e != null);
  const both = days.filter((d) => d.co2.g != null);
  if (!c) return [intro("The carbon behind your energy."), h("p", { class: "empty" }, "Add a grid carbon sensor under house.carbon_intensity in config.yaml.")];
  const series = [{ name: "Carbon per kWh", color: C.house, values: c.g_per_kwh_by_hour }];
  return [
    intro("The CO₂ from your gas, electricity and car. Gas is the same at every hour; electricity depends on what the grid is running on."),
    about("carbon"),
    rangeRow(),
    grid(
      columnCard({
        wide: true, title: "Carbon", days: both, fmt: (v) => `${num(v, 1)} kg`, axis: (v) => `${num(v)} kg`,
        parts: [{ name: "House electricity", color: C.house, get: (d) => d.co2.e - d.co2.ev }, { name: "Gas", color: C.gas, get: (d) => d.co2.g }, { name: "Car", color: C.car, get: (d) => d.co2.ev }],
        how: ["Electricity is each half hour's use times the grid's carbon in that hour, from Electricity Maps. Gas is 183 g per kWh burnt, the UK government's figure.", "It covers energy used at home only: not petrol, flights, food or what you buy. Car charging is included in the house before Octopus began reporting it separately."],
      }),
      card({
        title: "How clean electricity is through the day",
        says: `Cleanest around ${c.value}, dirtiest around ${hhLabel(c.g_per_kwh_by_hour.indexOf(Math.max(...c.g_per_kwh_by_hour)), 24)}. Average over the last 30 days.`,
        draw: lines({ labels: series[0].values.map((_, i) => `${hhLabel(i, 24)} to ${hhLabel(i + 1, 24)}`), series, yFmt: (v) => `${num(v)} g`, fmt: (v) => `${num(v)} g per kWh`, xTicks: hourTicks(24), short: hours(24), zero: true }),
        numbers: numbersOf("From", series[0].values.map((_, i) => hhLabel(i, 24)), series, (v) => `${num(v)} g`),
        how: "Grams of CO₂ for each kWh you take at that hour. It falls overnight, when demand is low and wind and nuclear cover more of it, and rises at teatime when gas power stations start up.",
      }),
      card({
        title: "How clean the grid was",
        empty: days.length > 1 ? null : "No data for this yet.",
        draw: days.length > 1 ? lines({ labels: days.map((d) => longDay(d.d)), series: [{ name: "Grid average", color: C.house, values: days.map((d) => d.co2.g_per_kwh) }], yFmt: (v) => `${num(v)} g`, fmt: (v) => `${num(v)} g per kWh`, xTicks: ticks(days.map((d) => shortDay(d.d)), 6), short: days.map((d) => shortDay(d.d)), zero: true }) : null,
        numbers: numbersOf("Day", days.map((d) => longDay(d.d)), [{ name: "Grid average", values: days.map((d) => d.co2.g_per_kwh) }], (v) => `${num(v)} g`),
        how: "The grid's daily average, which you can't control. Windy days are low; still, cold ones are high.",
      }),
    ),
  ];
}

function guide() {
  const H = data.history, S = H.sources, t = H.tariff;
  const when = (d) => (d ? longDay(d) : "nothing yet");
  const dl = (items) => h("dl", { class: "prose" }, items.flatMap(([a, b]) => [h("dt", {}, a), h("dd", {}, b)]));
  const src = table({
    head: ["What", "Where it comes from", "Covers", "Good to know"],
    rows: [
      ["Live electricity", "Octopus Home Mini, every 10 seconds", silentSince() ? `nothing since ${moment(silentSince())}` : data.live ? `to ${clock(data.live.as_of)} today` : "not yet", "Arrives a few minutes late"],
      ["Settled electricity", "Octopus, every half hour", `${when(S.electricity_from)} to ${when(S.electricity_to)}`, S.electricity_costs_from ? `Costs and the car's share from ${longDay(S.electricity_costs_from)}` : "No costs yet"],
      ["Gas", "Octopus, every half hour", `${when(S.gas_from)} to ${when(S.gas_to)}`, "Up to two days behind"],
      ["Temperature outside", "Your weather station", `since ${when(S.outdoor_from)}`, "Gas can only be compared with the weather from then"],
      ...(H.outlook?.weather_service ? [["Weather to come, and past years", "Open-Meteo", "16 days ahead, and the last 15 years", "Sees your position to about 10 km"]] : []),
      ...Object.entries(S.rooms).map(([n, iso]) => [`${n} temperature`, "Home Assistant, every hour", iso ? `to ${clock(iso, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })}` : "nothing yet", iso && Date.now() - new Date(iso) > 6 * 36e5 ? "No recent reading: check its battery" : "Up to date"]),
    ],
  });
  src.querySelector("table").classList.add("words");
  return [
    intro("What the numbers mean, where they come from, and how far to trust them."),
    h("section", { class: "card" }, h("h3", {}, "Where the data comes from"), src),
    H.backup ? h("p", { class: "prose" }, `Everything is backed up each night. The latest is from ${longDay(H.backup.latest)}, ${H.backup.copied_at ? `and copies go to ${H.backup.copied_to}, last on ${longDay(H.backup.copied_at.slice(0, 10))}` : "but it is only on the same machine, so a broken disk would lose it"}.`) : null,
    h("h2", {}, "Using the charts"),
    h("p", { class: "prose" }, "Move over a chart, or tap it, to see the numbers. Drag across it with a mouse to zoom in, or use the + and − buttons and the arrows; double-click to go back. Click a name above a chart to hide or show it."),
    h("h2", {}, "The two kinds of electricity figure"),
    h("p", { class: "prose" }, "Live figures come from the Home Mini and are split into categories by Wattson. Settled figures come from Octopus a day or two later and are what you are billed for. The overview's live numbers and the day view use the first. The charts of bills, gas, the car and savings use the second. They can differ by a few per cent."),
    h("h2", {}, "Categories"),
    dl([...ORDER, ...ownCats()].map((c) => [catName(c), catHint(c)])),
    h("h2", {}, "Words used here"),
    dl([
      ["W and kW", "Power: how fast electricity is being used right now. 1 kW is 1,000 W."],
      ["kWh", "Energy: how much was used, and what you pay for. A 2 kW heater running for half an hour uses 1 kWh."],
      ["Full and cheap rate", `You pay ${t.full_p}p per kWh normally and ${t.cheap_p}p from ${t.cheap_from} to ${t.cheap_to}. Whenever Octopus charges the car, the whole house gets the cheap rate for that half hour.`],
      ["Standing charge", `A fixed cost for being connected: ${t.standing_p}p a day for electricity, and a separate one for gas.`],
      ["Settled", "Confirmed by Octopus from the meter, and final apart from rare corrections."],
      ["Expected gas", "What your past use says a day with that weather should take. It is fitted to your house, and includes when your heating starts to matter."],
      ["Always-on load", "The lowest the house drops to. It is on 8,766 hours a year, so every 100 W of it is 877 kWh."],
    ]),
    h("h2", {}, "What to be careful with"),
    dl([
      ["Categories are educated guesses", "Only the car, washing machine and lights are measured or known. Two appliances of similar power can be swapped. Totals are right even when a label isn't."],
      ["Yearly savings assume the rest of the year looks like the data so far", `There are ${H.days.filter((d) => d.e?.gbp != null).length} days with electricity costs. Estimates settle down as a full year builds up.`],
      ["Forecasts assume you carry on as you are", "They know your habits and the weather, not your plans. The Forecast tab shows how far out they have been."],
      H.outlook?.heating?.uses.includes("before") ? null : ["Gas forecasts treat each day alone", "A mild day after a cold spell looks high, because the house is still warming up."],
      ["Appliance sensors can report late", "Some send their energy in one jump, so a use can land in the wrong hour."],
      ["Anyone at home can open this page", "It has no login. The only things it can change are on the Devices tab: which category a device is in, what it feeds, what is linked, and your estimates."],
    ].filter(Boolean)),
  ];
}

// Where all the electricity goes. What a device measures is drawn solid; what Wattson works out from the meter is
// striped. The always-on part is split into your guesses (Electricity tab, baseload card) and what's left.
const measuredCats = () => new Set((data.devices?.devices ?? []).filter((d) => d.category).map((d) => d.category));
// Your estimates. Older ones have no hours, which means always on.
const estimates = () => (data.devices?.estimates ?? []).map((x) => ({ hours: 24, ...x }));
// Those that split up the always-on part: on all day, and not inside a plug that already measures them.
const alwaysOnGuesses = () => estimates().filter((x) => !x.on && x.hours >= 24);
const guessW = () => sum(alwaysOnGuesses().map((x) => x.watts));
const perYear = (w, hours = 24) => (w * hours * 365 * (data.history?.average_p ?? 30)) / 100000;
const GUESSED = "always_on_guessed";

// How sure each category is: measured by its own sensor, learned from Home Assistant saying when something is on,
// recognised by its pattern on the meter, or not explained at all. Less sure is drawn with wider gaps in the stripes.
const SURE = [
  { kind: "solid", tag: "", what: "measured" },
  { kind: "hatch", tag: " (learned)", what: "learned from Home Assistant" },
  { kind: "sparse", tag: " (recognised)", what: "recognised by its pattern" },
  { kind: "faint", tag: "", what: "not explained yet" },
];
const PATTERNED = new Set(["kettle", "cooking", "heating", "late_night", GUESSED]);
const learnedCats = () => new Set(["lighting", ...(data.devices?.signals ?? []).map((x) => x.category)]);

function sureness(c, measured = measuredCats(), learned = learnedCats()) {
  if (measured.has(c)) return 0;
  if (learned.has(c)) return 1;
  return PATTERNED.has(c) ? 2 : 3;
}

function whereSeries(cats, valueOf, guessOf) {
  const measured = measuredCats(), learned = learnedCats();
  const sure = (c) => sureness(c, measured, learned);
  const order = [...cats].sort((a, b) => sure(a) - sure(b) || byOrder(a, b));
  let n = 0;
  const colour = (c) => { const k = SURE[sure(c)].kind, i = (n++ % 8) + 1; return k === "solid" ? `var(--c${i})` : `${k}-${i}`; };
  const out = [];
  for (const c of order) {
    if (c === "always_on" && guessW() > 0) {
      out.push({ name: "Always-on: your guesses", color: colour(GUESSED), sure: 2, values: guessOf((v) => v.g) });
      out.push({ name: "Always-on: not explained", color: colour(c), sure: 3, values: guessOf((v) => v.rest) });
    } else out.push({ name: `${catName(c)}${SURE[sure(c)].tag}`, color: colour(c), sure: sure(c), values: valueOf(c) });
  }
  return out.filter((x) => x.values.some((v) => v > 0));
}

/** "40% measured, 10% learned from Home Assistant, ..." for the series given, the car left out. */
function sureSays(series) {
  const house = series.filter((x) => !x.name.startsWith(catName("ev")));
  const all = Math.max(0.001, sum(house.map((x) => sum(x.values.map((v) => v ?? 0)))));
  const parts = SURE.map((t, k) => [t.what, sum(house.filter((x) => x.sure === k).map((x) => sum(x.values.map((v) => v ?? 0))))]);
  const pct = (v) => ((100 * v) / all < 1 ? "under 1%" : `${num((100 * v) / all)}%`);
  return parts.filter(([, v]) => v > 0).map(([what, v]) => `${pct(v)} ${what}`).join(", ");
}

/** Split an always-on amount into the part your guesses cover and the rest. ``full`` is what the guesses add up to. */
const splitOn = (on, full) => { const g = Math.min(on ?? 0, full); return { g, rest: Math.max(0, (on ?? 0) - g) }; };

function whereCard() {
  const how = ["Solid is measured by a plug or a device's own sensor, so it's exact. The rest is worked out from the whole-house meter, and the wider the gaps in its stripes, the less sure it is.", "Close stripes are learned: Home Assistant says when the thing is on, and Wattson learned what it draws. Wider stripes are recognised by their pattern alone, such as a kettle's short burst. The faintest are not explained yet.", `The always-on part is split in two: your always-on estimates on the Devices tab (${watts(guessW())} in all) and whatever is left.`, "On a day the car charges it dwarfs the rest. Click its name in the legend to hide it."];
  const box = ui.where === "today" ? whereToday(how) : whereDays(how);
  const choice = h("div", { class: "row" }, h("div", { class: "pair", role: "group", "aria-label": "Period" },
    [["days", "Each day"], ["today", "Today, to the latest reading"]].map(([v, name]) => h("button", { type: "button", "aria-pressed": String(ui.where === v), onclick: () => { ui.where = v; render(); } }, name))));
  box.querySelector("h3").after(choice);
  return box;
}

const TITLE = "Where all the electricity goes";

function whereDays(how) {
  const T = data.history.category_trend ?? { days: [] };
  // A day the readings stopped on stays the newest live one until they return, and is filled in like any other.
  const L = T.days.some((r) => r.filled && r.d === data.live?.day) ? null : data.live;
  const rows = [...T.days.filter((r) => r.d !== L?.day).slice(-(ui.range || 400)), ...(L ? [{ d: L.day, kwh: L.kwh, today: true }] : [])];
  if (rows.length < 2) return card({ wide: true, title: TITLE, empty: "This needs two days recorded by Wattson." });
  const cats = new Set(rows.flatMap((r) => Object.keys(r.kwh)));
  const hoursIn = (r) => (r.today ? Math.min(24, Math.max(0.1, (Date.parse(L.as_of) - Date.parse(`${L.day}T00:00:00`)) / 36e5)) : 24);
  const series = whereSeries(cats, (c) => rows.map((r) => r.kwh[c] ?? 0), (pick) => rows.map((r) => pick(splitOn(r.kwh.always_on, (guessW() * hoursIn(r)) / 1000))));
  const labels = rows.map((r) => (r.today ? `${longDay(r.d)} (so far)` : longDay(r.d)));
  return card({
    wide: true, title: TITLE, keys: series,
    says: `Over these ${rows.length} days, the house's use, car left out, was ${sureSays(series)}.`,
    draw: columns({ labels, series, yFmt: kwhAxis, fmt: kwh, xTicks: ticks(rows.map((r) => shortDay(r.d))), total: true }),
    numbers: () => ({ head: ["Day", ...series.map((x) => x.name)], rows: rows.map((r, i) => [labels[i], ...series.map((x) => kwh(x.values[i]))]) }),
    how: rows.some((r) => r.filled) ? [...how, FILLED] : how,
  });
}

// Today's detail comes from its own file, fetched once per new reading.
const today = { key: null, detail: null };
function whereToday(how) {
  const L = silentSince() ? null : data.live, key = `${L?.day}|${L?.as_of}`;
  if (!L) return card({ wide: true, title: TITLE, empty: "There are no live readings at the moment." });
  if (today.key !== key) {
    today.key = key;
    fetch(`api/day/${L.day}.json`).then((r) => (r.ok ? r.json() : null)).catch(() => null).then((d) => { today.detail = d; if (ui.tab === "electricity" && ui.where === "today") render(); });
  }
  const detail = today.detail?.day === L?.day ? today.detail : null;
  if (!detail?.n) return card({ wide: true, title: TITLE, empty: "Loading today…" });
  const n = detail.n.length, got = (i) => detail.n[i] > 0;
  const series = whereSeries(new Set(Object.keys(detail.w)), (c) => detail.w[c].map((v, i) => (got(i) ? v : null)), (pick) => (detail.w.always_on ?? []).map((v, i) => (got(i) ? pick(splitOn(v, guessW())) : null)));
  return card({
    wide: true, title: TITLE, keys: series,
    says: `${watts(Math.round(L.total_w ?? sum(Object.values(L.power))))} now. So far today: ${sureSays(series)}. The last few minutes are still being worked out.`,
    draw: dayStack({ labels: detail.n.map((_, i) => hhLabel(i, n)), series, price: detail.n.map((_, i) => detail.price?.[Math.floor((i * 48) / n)] ?? null), full: (data.history.tariff.full_p + data.history.tariff.cheap_p) / 2, yFmt: watts, xTicks: hourTicks(n), short: hours(n) }),
    numbers: () => ({ head: ["Time", ...series.map((x) => x.name)], rows: detail.n.map((_, i) => i).filter((i) => i % 6 === 0 && got(i)).map((i) => [hhLabel(i, n), ...series.map((x) => (x.values[i] == null ? null : watts(x.values[i])))]) }),
    how,
  });
}

// When the use nothing explains yet happens, so you know when to look: the evening, the daytime at weekends.
function unexplainedCard() {
  const U = data.history.unexplained;
  const both = (k) => (U?.[k]?.background ?? []).map((b, i) => (b == null ? null : b + (U[k].unidentified?.[i] ?? 0)));
  const series = [{ name: "Weekdays", color: C.house, values: both("weekdays") }, { name: "Weekends", color: C.gas, values: both("weekends") }].filter((x) => x.values.length);
  const enough = U?.days && U.days.weekdays + U.days.weekends >= 7 && series.length;
  const labels = Array.from({ length: 24 }, (_, i) => `${hhLabel(i, 24)} to ${hhLabel(i + 1, 24)}`);
  let says = null;
  if (enough) {
    const w = series[0].values, top = w.indexOf(Math.max(...w.filter((v) => v != null)));
    const evening = avg(w.slice(17, 22).filter((v) => v != null)), night = avg(w.slice(1, 5).filter((v) => v != null));
    says = `On weekdays it peaks around ${hhLabel(top, 24)}: about ${watts(Math.round(evening ?? 0))} on average from 17:00 to 22:00, against ${watts(Math.round(night ?? 0))} in the small hours.`;
  }
  return card({
    wide: true, title: "When the unexplained use happens",
    says,
    empty: enough ? null : "This needs a week of readings.",
    keys: series.map((x) => ({ ...x, line: true })),
    draw: enough ? lines({ labels, series, yFmt: watts, xTicks: hourTicks(24), short: hours(24), zero: true }) : null,
    numbers: numbersOf("From", labels.map((_, i) => hhLabel(i, 24)), series, watts),
    how: [`Background and Unidentified added together: what Wattson can't yet put a name to, above the always-on load. The average for each hour over the last ${U?.days ? U.days.weekdays + U.days.weekends : 30} days recorded.`, "A bump that comes at the same time every day is worth chasing. Plug something in on a measuring plug, or link it on the Devices tab, and that part moves out of here."],
  });
}

// What makes up the baseload: the lowest the house drops to (the same figure as everywhere else), split into
// measured devices at their quietest, your always-on estimates, and what's left over.
function baseloadCard() {
  const H = data.history;
  // At its quietest hours over 30 days; a device too new for that counts at what it draws now.
  const quiet = (d) => d.used?.idle_w ?? data.live?.devices?.[d.entity] ?? d.watts ?? 0;
  const all = data.devices?.devices ?? [];
  const whole = (d) => d.parent && all.some((x) => x.device === d.parent && !x.parent && x.category);
  const devs = all.filter((d) => d.category && !whole(d) && !["ev", "laundry"].includes(d.category) && quiet(d) > 0)
    .map((d) => ({ ...d, quiet: quiet(d) })).sort((a, b) => b.quiet - a.quiet);
  const lowest = H.insights.base_load_change?.base_load_w ?? H.days.filter((d) => d.e?.low_w).at(-1)?.e.low_w ?? null;
  const guesses = alwaysOnGuesses();
  const measured = sum(devs.map((d) => d.quiet)), guessed = sum(guesses.map((x) => x.watts));
  const left = (lowest ?? 0) - measured - guessed;
  const parts = [
    ...devs.map((d, i) => ({ name: `${deviceName(d)} (measured${d.used?.idle_w == null ? ", now" : ""})`, value: d.quiet, color: `var(--c${(i % 8) + 1})` })),
    ...guesses.map((x, i) => ({ name: `${x.name} (your estimate)`, value: x.watts, color: `hatch-${(i % 8) + 1}` })),
    ...(left > 0 ? [{ name: "Not explained yet", value: left, color: "var(--other)" }] : []),
  ];
  const year = (w) => gbp(perYear(w), 0);
  const box = card({
    wide: true,
    title: "What makes up your baseload",
    says: lowest == null ? null : `The house never drops below about ${watts(Math.round(lowest))}, about ${year(lowest)} a year. ${watts(Math.round(measured))} of that is measured by plugs and ${watts(Math.round(guessed))} is your estimates. ${left >= 0 ? `${watts(Math.round(left))} isn't explained yet.` : `Together they come to ${watts(Math.round(-left))} more than that, so some estimates are probably high.`}`,
    empty: lowest == null ? "This needs a few days of settled readings." : null,
    draw: segments({ parts, fmt: (v) => watts(Math.round(v)) }),
    numbers: () => ({ head: ["Part", "Watts", "A year"], rows: parts.map((x) => [x.name, watts(Math.round(x.value)), year(x.value)]) }),
    how: ["The baseload is the lowest the house drops to: the average of its three quietest half hours each day, the same figure as the chart of it below. Measured devices count at their quietest hours over 30 days.", "Your estimates are kept on the Devices tab. Only those on all day, and not on a plug that already measures them, are counted here.", "A year's cost uses your average price per kWh."],
  });
  box.append(h("p", { class: "says" }, h("button", { type: "button", class: "go", onclick: () => go("devices") }, "Change your estimates on the Devices tab")));
  return box;
}

// Topology: where the meter's power goes right now, as a tree. Measured devices are exact; the rest is
// Wattson's split of the meter, so the whole thing is approximate.
function topologyTab() {
  const L = data.live, D = data.devices;
  if (!L) return [intro("Where the power goes right now."), h("p", { class: "empty" }, "Waiting for the first reading.")];
  const now = L.devices ?? {}, power = L.power ?? {}, lit = L.insights?.lights_on?.lights ?? {};
  const names = new Map((D?.switchables ?? []).map((x) => [x.entity, x]));
  const measured = (D?.devices ?? []).filter((d) => d.category && !(d.parent && (D.devices ?? []).some((x) => x.device === d.parent && x.category)));
  const fedBy = new Map(measured.flatMap((d) => (d.feeds ?? []).map((e) => [e, d])));
  const w = (d) => now[d.entity] ?? d.watts ?? 0;
  const total = L.total_w ?? sum(Object.values(power));
  const colour = (c) => CATS[c]?.[1] ?? (ownCats().includes(c) ? `var(--c${(ownCats().indexOf(c) % 8) + 1})` : "var(--other)");

  const leaf = (entity) => {
    const x = lit[entity], n = names.get(entity)?.name ?? entity;
    const on = x ? x.on : null;
    const watt = x?.on && x.watts ? x.watts : 0;
    return { name: n, w: watt, note: on == null ? "a socket" : on ? `on${x.watts ? "" : ", wattage not learned yet"}` : "off", colour: "var(--c4)", dim: on === false };
  };
  const guess = (x) => ({ name: x.name, w: x.hours >= 24 ? x.watts : 0, note: x.hours >= 24 ? "your estimate" : `your estimate, ${num(x.hours, 1)} hours a day`, colour: "var(--other)", dim: x.hours < 24 });
  const deviceNode = (d) => {
    const kids = [...(d.feeds ?? []).map(leaf), ...estimates().filter((x) => x.on === d.entity).map(guess)];
    const used = sum(kids.map((k) => k.w));
    if (kids.length) kids.push({ name: "Everything else on it", w: Math.max(0, w(d) - used), note: "standby, controllers, anything not ticked or estimated", colour: colour(d.category) });
    return { name: deviceName(d), w: w(d), note: `${catName(d.category)}${assumed(d) ? ", estimated while its sensor is offline" : ""}`, colour: colour(d.category), kids };
  };
  const rooms = new Map();
  for (const d of measured) rooms.set(d.area ?? "No room", [...(rooms.get(d.area ?? "No room") ?? []), d]);
  const measuredNode = {
    name: "Measured by their own sensors", note: "exact",
    kids: [...rooms].map(([room, ds]) => ({ name: room, note: "room", kids: ds.map(deviceNode) })),
  };
  const looseLights = Object.entries(lit).filter(([e, x]) => x.on && !fedBy.has(e)).map(([e]) => leaf(e));
  const cats = new Set(measured.map((d) => d.category));
  const rest = Object.entries(power).filter(([c, v]) => !cats.has(c) && c !== "lighting" && v > 0).sort(([a], [b]) => byOrder(a, b));
  const guessed = {
    name: "Worked out from the meter", note: "approximate",
    kids: [
      ...(power.lighting ? [{ name: "Lights not on a measured plug", w: power.lighting, note: "learned wattages", colour: colour("lighting"), kids: looseLights }] : []),
      ...rest.map(([c, v]) => ({ name: catName(c), w: v, note: CATS[c]?.[2] ?? "", colour: colour(c) })),
    ],
  };
  const fill = (n) => { (n.kids ?? []).forEach(fill); if (n.w == null) n.w = sum((n.kids ?? []).map((k) => k.w)); return n; };
  const root = fill({ name: "Electricity meter", w: total, note: `at ${new Date(L.as_of).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}`, kids: [measuredNode, guessed] });
  const gap = total - measuredNode.w - guessed.w;

  const row = (n, depth) => h("li", { class: n.dim ? "dim" : null },
    h("div", { class: "node" },
      h("span", { class: "nm" }, n.name, n.note ? h("small", {}, n.note) : null),
      h("span", { class: "tbar" }, h("span", { style: `width:${Math.min(100, (100 * n.w) / Math.max(total, 1)).toFixed(1)}%;background:${n.colour ?? "var(--axis)"}` })),
      h("b", {}, watts(Math.round(n.w)))),
    n.kids?.length ? h("ul", {}, n.kids.filter((k) => depth < 1 || k.w > 0 || k.dim || k.note === "a socket").map((k) => row(k, depth + 1))) : null);

  return [
    intro("Where the power is going right now, from the meter down to each plug and light. Plugs are measured; the rest is Wattson's estimate, so treat it as approximate."),
    grid(h("section", { class: "card wide" }, h("h3", {}, "Power topology"),
      h("p", { class: "says" }, `${watts(Math.round(total))} through the meter: ${watts(Math.round(measuredNode.w))} measured directly, ${watts(Math.round(guessed.w))} worked out.`),
      h("ul", { class: "topo" }, row(root, 0)),
      Math.abs(gap) > 30 ? h("p", { class: "says" }, `${watts(Math.round(Math.abs(gap)))} ${gap > 0 ? "isn't" : "is more than"} accounted for: readings arrive at different moments, so the parts rarely add up exactly.`) : null,
      h("div", { class: "foot" }, h("details", {}, h("summary", {}, "How to read this"),
        h("p", {}, "Each figure is the average of the last five minutes, the same window as the Overview."),
        h("p", {}, "Rooms are Home Assistant's areas. Lights and sockets sit under the plug they're ticked against on the Devices tab, with what's left on that plug shown as Everything else on it."),
        h("p", {}, "A light shows its learned wattage when it's on. A strip socket shows no figure of its own: the strip doesn't measure power."))))),
  ];
}

// Navigation

const TABS = {
  overview: { name: "Overview", show: overview },
  day: { name: "Day by day", show: dayTab },
  electricity: { name: "Electricity", show: electricity },
  appliances: { name: "Appliances and lights", show: appliancesTab },
  devices: { name: "Devices", show: devicesTab },
  topology: { name: "Topology", show: topologyTab },
  gas: { name: "Gas and heating", show: gas },
  car: { name: "Car", show: car },
  bill: { name: "Bill", show: billTab },
  forecast: { name: "Forecast", show: forecastTab },
  savings: { name: "Savings", show: savings },
  carbon: { name: "Carbon", show: carbon },
  guide: { name: "Guide", show: guide },
};
const nav = document.getElementById("tabs"), view = document.getElementById("view"), fresh = document.getElementById("fresh");

function go(tab) {
  if (location.hash === `#${tab}`) return;
  location.hash = tab;
}

function drawTabs() {
  nav.replaceChildren(...Object.entries(TABS).map(([id, t]) => h("button", { role: "tab", id: `tab-${id}`, "aria-selected": String(id === ui.tab), "aria-controls": "view", tabIndex: id === ui.tab ? 0 : -1, onclick: () => go(id) }, t.name)));
}
// The kit puts the tabs down the left once there are 11 or more; then the arrow keys go up and down.
const sideNav = () => document.body.classList.contains("nt-nav-side");
new MutationObserver(() => nav.setAttribute("aria-orientation", sideNav() ? "vertical" : "horizontal")).observe(document.body, { attributes: true, attributeFilter: ["class"] });
nav.addEventListener("keydown", (e) => {
  const move = (sideNav() ? { ArrowUp: -1, ArrowDown: 1 } : { ArrowLeft: -1, ArrowRight: 1 })[e.key];
  if (!move) return;
  e.preventDefault();
  const ids = Object.keys(TABS);
  go(ids[(ids.indexOf(ui.tab) + move + ids.length) % ids.length]);
  setTimeout(() => document.getElementById(`tab-${ui.tab}`).focus());
});

function render() {
  hideTip();
  if (!data.history) return;
  const top = scrollY;
  view.setAttribute("aria-labelledby", `tab-${ui.tab}`);
  view.replaceChildren(...[silentNote(), ...TABS[ui.tab].show()].flat().filter(Boolean));
  scrollTo(0, top);
}

function route() {
  const tab = location.hash.slice(1);
  ui.tab = TABS[tab] ? tab : "overview";
  document.title = `${TABS[ui.tab].name} · Wattson`;
  drawTabs();
  render();
  scrollTo(0, 0);
}
addEventListener("hashchange", route);

// Loading

async function get(name) {
  const r = await fetch(`api/${name}.json`);
  if (r.status === 404) return null;
  if (!r.ok) throw new Error(`${name}: ${r.status}`);
  return r.json();
}

/** Redraw only when nobody is in the middle of reading a tooltip or using a control. */
const busy = () => document.activeElement?.matches("input, select, svg") || view.querySelector("details[open], .zoomed");

async function refresh() {
  try {
    const [live, history, days, devices, status] = await Promise.all(["live", "history", "days", "devices", "status"].map(get));
    const changed = live?.generated !== data.live?.generated || history?.generated !== data.history?.generated;
    const first = !data.history, was = silentSince();
    Object.assign(data, { live, history, days: days?.days ?? [], devices, status });
    const silent = silentSince();
    fresh.textContent = silent ? `No live readings since ${moment(silent)}` : live ? `Updated ${clock(live.generated)}${history?.filling ? ". Still fetching older readings" : ""}` : "Waiting for the first readings…";
    if (!history) view.replaceChildren(intro("Wattson is starting up. This page fills in within a few minutes."));
    else if (first || (!busy() && Boolean(was) !== Boolean(silent)) || (changed && !busy() && ["overview", "day"].includes(ui.tab))) render();
  } catch {
    fresh.textContent = "Can't reach Wattson. Trying again…";
  }
}

async function showAbout() {
  const a = await get("about").catch(() => null);
  if (!a) return;
  const built = a.built && clock(a.built, { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
  document.getElementById("about").replaceChildren(
    `Wattson ${a.version}`,
    ...(a.commit ? [" · ", h("a", { href: a.url, target: "_blank", rel: "noopener noreferrer" }, a.commit)] : []),
    ...(built ? [` · built ${built}`] : []),
  );
}

drawTabs();
route();
refresh();
showAbout();
setInterval(refresh, 60_000);
// A phone stops the timer while the app is in the background, so catch up when it is opened again.
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
