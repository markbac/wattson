// Small SVG charts: each is drawn at its container's width, has a tooltip for mouse, touch and
// keyboard, and a table with the same numbers.

const NS = "http://www.w3.org/2000/svg";

export function h(tag, props = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k in e && k !== "list") e[k] = v;
    else e.setAttribute(k, v);
  }
  e.append(...children.flat().filter((c) => c != null && c !== false));
  return e;
}

function s(tag, attrs = {}, ...children) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) e.setAttribute(k, v);
  e.append(...children.filter((c) => c != null));
  return e;
}

const text = (x, y, str, cls = "axis", anchor = "middle") => s("text", { x, y, class: cls, "text-anchor": anchor }, str);

// Colour. A name such as "hatch-3" is the third colour with stripes. The wider the gaps between stripes, the less
// sure the figure: "hatch" is close stripes, "sparse" wider ones and "faint" only thin lines of colour.

export const PATTERNS = { hatch: [6, 2], sparse: [7, 4], faint: [7, 5] }; // [size, gap] in pixels
export const isHatch = (c) => /^(hatch|sparse|faint)-\d$/.test(c ?? "");
const svgFill = (c) => (isHatch(c) ? `url(#${c})` : c);
/** On a line, stripes become dashes. */
const solid = (c) => (isHatch(c) ? `var(--c${c.split("-")[1]})` : c);
export function paint(el, c) {
  if (isHatch(c)) el.classList.add(c);
  else el.style.background = c;
}
const defs = s("svg", { width: 0, height: 0, class: "defs", "aria-hidden": "true" });
for (const [kind, [size, gap]] of Object.entries(PATTERNS)) {
  for (let i = 1; i <= 8; i++) {
    defs.append(s("pattern", { id: `${kind}-${i}`, width: size, height: size, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" },
      s("rect", { width: size, height: size, fill: `var(--c${i})` }), s("rect", { width: gap, height: size, class: "hatch-line" })));
  }
}
document.body.append(defs);

// Tooltip

const tip = h("div", { class: "tip", role: "status", hidden: true });
document.body.append(tip);

function showTip(x, y, title, rows) {
  tip.replaceChildren(
    h("div", { class: "tip-title" }, title),
    ...rows.map((r) => {
      const key = h("span", { class: "tip-key" });
      if (r.color) paint(key, r.color);
      return h("div", { class: "tip-row" }, key, h("b", {}, r.value), h("span", {}, r.name));
    }),
  );
  tip.hidden = false;
  const w = tip.offsetWidth, hgt = tip.offsetHeight;
  const left = x + 14 + w > innerWidth - 8 ? x - w - 14 : x + 14;
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${Math.min(innerHeight - hgt - 8, Math.max(8, y - hgt / 2))}px`;
}
export const hideTip = () => { tip.hidden = true; };
addEventListener("scroll", hideTip, { passive: true });

// Zoom

/**
 * Lets a chart be drawn for part of its data. `make` draws from a spec; `cut` is how the spec is cut down to
 * positions a to b. Labels along the bottom are picked again, as the original ones may all fall outside.
 */
function zoomable(spec, make, cut) {
  const n = spec.labels.length;
  const draw = make(spec);
  draw.n = n;
  /** The same chart without some of its series. */
  draw.without = (names) => zoomable({
    ...spec,
    series: spec.series.filter((x) => !names.has(x.name)),
    line: spec.line && !names.has(spec.line.name) ? spec.line : null,
    range: names.size ? null : spec.range,
  }, make, cut);
  draw.part = (a, b) => {
    const kept = spec.xTicks.filter(({ i }) => i >= a && i <= b).map(({ i, label }) => ({ i: i - a, label }));
    const names = (spec.short ?? spec.labels).slice(a, b + 1);
    const step = Math.max(1, Math.ceil(names.length / 8));
    const xTicks = kept.length >= 4 ? kept : names.map((label, i) => ({ i, label })).filter(({ i }) => i % step === 0);
    return make({ ...spec, ...cut(spec, (xs) => xs.slice(a, b + 1), a, b), labels: spec.labels.slice(a, b + 1), xTicks });
  };
  return draw;
}

const SMALLEST = 6;

function zoomControls(plot) {
  const full = plot.draw;
  let a = 0, b = full.n - 1;
  const set = (from, to) => {
    const span = Math.max(SMALLEST - 1, Math.min(full.n - 1, to - from));
    a = Math.max(0, Math.min(full.n - 1 - span, from));
    b = a + span;
    const all = a === 0 && b === full.n - 1;
    plot.draw = all ? plot.source : plot.source.part(a, b);
    plot.classList.toggle("zoomed", !all);
    hideTip();
    redraw(plot);
    for (const x of [out, left, right, reset]) x.disabled = all;
    left.disabled ||= a === 0;
    right.disabled ||= b === full.n - 1;
    inn.disabled = b - a + 1 <= SMALLEST;
  };
  const scale = (f) => { const mid = (a + b) / 2, half = ((b - a) * f) / 2; set(Math.round(mid - half), Math.round(mid + half)); };
  const shift = (d) => { const by = Math.max(1, Math.round((b - a) / 2)) * d; set(a + by, b + by); };
  const button = (text, label, onclick) => h("button", { type: "button", title: label, "aria-label": label, onclick }, text);
  const inn = button("+", "Zoom in", () => scale(0.5));
  const out = button("−", "Zoom out", () => scale(2));
  const left = button("←", "Earlier", () => shift(-1));
  const right = button("→", "Later", () => shift(1));
  const reset = button("Reset", "Show everything", () => set(0, full.n - 1));
  for (const x of [out, left, right, reset]) x.disabled = true;

  // Drag across the chart with a mouse or pen. Touch is left for scrolling and the tooltip, so it uses the buttons.
  let from = null;
  const box = h("div", { class: "zoom-box", hidden: true });
  plot.after(box);
  const x = (e) => e.clientX - plot.getBoundingClientRect().left;
  plot.addEventListener("pointerdown", (e) => {
    if (e.button === 0 && e.pointerType !== "touch") { from = x(e); e.preventDefault(); plot.setPointerCapture?.(e.pointerId); }
  });
  plot.addEventListener("pointermove", (e) => {
    if (from == null) return;
    const to = x(e);
    box.hidden = Math.abs(to - from) < 8;
    box.style.left = `${plot.offsetLeft + Math.min(from, to)}px`;
    box.style.width = `${Math.abs(to - from)}px`;
    box.style.top = `${plot.offsetTop + 10}px`;
    box.style.height = `${plot.offsetHeight - 34}px`;
  });
  const end = (e) => {
    if (from == null) return;
    const [lo, hi] = [from, x(e)].sort((p, q) => p - q);
    from = null;
    box.hidden = true;
    const g = plot.firstChild?.geometry;
    if (e.type !== "pointerup" || hi - lo < 8 || !g) return;
    const at = (px) => Math.max(0, Math.min(g.n - 1, g.band ? Math.floor((px - g.left) / g.step) : Math.round((px - g.left) / g.step)));
    const start = a;
    set(start + at(lo), start + at(hi));
  };
  plot.addEventListener("pointerup", end);
  plot.addEventListener("pointercancel", end);
  plot.addEventListener("dblclick", () => set(0, full.n - 1));
  plot.refresh = () => set(a, b);
  return h("div", { class: "zoom", role: "group", "aria-label": "Zoom" }, inn, out, left, right, reset, h("span", {}, "Drag across the chart to zoom in"));
}

// Scales

function niceTicks(lo, hi, n = 4) {
  if (hi <= lo) hi = lo + 1;
  const raw = (hi - lo) / n;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((x) => x >= raw);
  const out = [];
  for (let v = Math.floor(lo / step) * step; v < hi + step * 0.999; v += step) out.push(+v.toPrecision(12));
  return out;
}

const finite = (xs) => xs.filter((v) => v != null && Number.isFinite(v));

/** Axes shared by the charts with a numeric y and an ordered x. */
function frame({ w, height = 220, n, lo, hi, yFmt, xTicks, left = 46, right = 10, band = false }) {
  const top = 10, bottom = 24;
  const ticks = niceTicks(lo, hi);
  // Wide enough for the longest axis label, units and all.
  left = Math.max(left, 12 + 6.6 * Math.max(...ticks.map((v) => String(yFmt(v)).length)));
  lo = ticks[0];
  hi = ticks.at(-1);
  const iw = w - left - right, ih = height - top - bottom;
  const y = (v) => top + ih - ((v - lo) / (hi - lo)) * ih;
  const step = band ? iw / n : iw / Math.max(1, n - 1);
  const x = (i) => left + (band ? (i + 0.5) * step : i * step);
  const root = s("svg", { width: w, height, viewBox: `0 0 ${w} ${height}`, role: "img", tabindex: 0 });
  root.geometry = { left, step, band, n };
  for (const t of ticks) {
    root.append(
      s("line", { x1: left, x2: w - right, y1: y(t), y2: y(t), class: t === 0 || t === lo ? "base" : "grid" }),
      text(left - 6, y(t) + 4, yFmt(t), "axis", "end"),
    );
  }
  let last = -Infinity;
  for (const { i, label } of xTicks) {
    const half = label.length * 3.2;
    const px = Math.min(w - right - half, Math.max(left + half, x(i)));
    if (px - half < last + 10) continue;
    root.append(text(px, height - 6, label));
    last = px + half;
  }
  return { root, x, y, step, top, left, right, iw, ih, height, lo, hi, w };
}

/** One readout for whatever column or point is nearest, by pointer or arrow keys. */
function readout(f, n, band, describe, mark) {
  const { root } = f;
  let at = -1;
  const go = (i, cx, cy) => {
    at = Math.max(0, Math.min(n - 1, i));
    const d = describe(at);
    if (!d) return clear();
    mark(at);
    showTip(cx, cy, d.title, d.rows);
  };
  const clear = () => { at = -1; mark(-1); hideTip(); };
  root.addEventListener("pointermove", (e) => {
    const px = e.clientX - root.getBoundingClientRect().left;
    const i = band ? Math.floor((px - f.left) / f.step) : Math.round((px - f.left) / f.step);
    go(i, e.clientX, e.clientY);
  });
  root.addEventListener("pointerleave", clear);
  root.addEventListener("blur", clear);
  root.addEventListener("keydown", (e) => {
    const move = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (!move) return;
    e.preventDefault();
    const i = at < 0 ? (move > 0 ? 0 : n - 1) : at + move;
    const box = root.getBoundingClientRect();
    go(i, box.left + f.x(Math.max(0, Math.min(n - 1, i))), box.top + f.height / 2);
  });
}

/** Column with a rounded top. */
function column(x, y, w, hgt, round) {
  const r = round ? Math.min(4, w / 2, hgt) : 0;
  return `M${x},${y + hgt}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + hgt}Z`;
}

const part = (x, cut) => x && { ...x, values: cut(x.values) };

/** Stacked columns, with an optional line in the same unit, or a range each total is likely to fall in. */
export const columns = (spec) =>
  zoomable(spec, drawColumns, (o, cut) => ({
    series: o.series.map((x) => part(x, cut)),
    line: part(o.line, cut),
    range: o.range && { lo: cut(o.range.lo), hi: cut(o.range.hi) },
  }));

function drawColumns({ labels, series, line, range, yFmt, fmt = yFmt, xTicks, total, height }) {
  return (w) => {
    const n = labels.length;
    const sums = labels.map((_, i) => series.reduce((a, x) => a + (x.values[i] || 0), 0));
    const hi = Math.max(0.001, ...sums, ...(line ? finite(line.values) : []), ...(range ? finite(range.hi) : []));
    const f = frame({ w, height, n, lo: 0, hi, yFmt, xTicks, band: true });
    const bw = Math.max(1, Math.min(24, f.step > 6 ? f.step * 0.72 : f.step - 1));
    const hover = s("rect", { y: f.top, height: f.ih, width: Math.max(f.step, 2), class: "hover", visibility: "hidden" });
    f.root.append(hover);
    for (let i = 0; i < n; i++) {
      let base = 0;
      const parts = series.filter((x) => x.values[i] > 0);
      parts.forEach((x, k) => {
        const y0 = f.y(base), y1 = f.y((base += x.values[i]));
        const gap = k > 0 && y0 - y1 > 4 ? 2 : 0;
        if (y0 - y1 - gap <= 0) return;
        f.root.append(s("path", { d: column(f.x(i) - bw / 2, y1, bw, y0 - y1 - gap, k === parts.length - 1), fill: svgFill(x.color) }));
      });
    }
    if (line) f.root.append(...path(line, f));
    if (range) {
      for (let i = 0; i < n; i++) {
        if (range.lo[i] == null) continue;
        const x = f.x(i), y0 = f.y(range.lo[i]), y1 = f.y(range.hi[i]), cap = Math.min(5, bw / 2);
        f.root.append(s("path", { d: `M${x},${y0}V${y1}M${x - cap},${y0}H${x + cap}M${x - cap},${y1}H${x + cap}`, class: "range" }));
      }
    }
    readout(f, n, true, (i) => {
      const rows = series.filter((x) => x.values[i] != null).map((x) => ({ name: x.name, value: fmt(x.values[i]), color: x.color }));
      if (line?.values[i] != null) rows.push({ name: line.name, value: fmt(line.values[i]), color: line.color });
      if (!rows.length) return { title: labels[i], rows: [{ name: "No data", value: "" }] };
      if (total && series.length > 1) rows.push({ name: "Total", value: fmt(sums[i]) });
      if (range?.lo[i] != null) rows.push({ name: "likely range", value: `${fmt(range.lo[i])} to ${fmt(range.hi[i])}` });
      return { title: labels[i], rows };
    }, (i) => {
      hover.setAttribute("visibility", i < 0 ? "hidden" : "visible");
      if (i >= 0) hover.setAttribute("x", f.x(i) - f.step / 2);
    });
    return f.root;
  };
}

function path(x, f) {
  const runs = [];
  let run = null;
  x.values.forEach((v, i) => {
    if (v == null) { run = null; return; }
    if (!run) runs.push((run = []));
    run.push([f.x(i), f.y(v)]);
  });
  return runs.map((r) =>
    r.length === 1
      ? s("circle", { cx: r[0][0], cy: r[0][1], r: 2, fill: solid(x.color) })
      : s("path", { d: "M" + r.map((p) => p.map((v) => v.toFixed(1)).join(",")).join("L"), class: "line", stroke: solid(x.color), "stroke-dasharray": isHatch(x.color) ? "6 5" : null }),
  );
}

/** Lines on one axis. */
export const lines = (spec) => zoomable(spec, drawLines, (o, cut) => ({ series: o.series.map((x) => part(x, cut)) }));

function drawLines({ labels, series, yFmt, fmt = yFmt, xTicks, zero = false, height }) {
  return (w) => {
    const vals = series.flatMap((x) => finite(x.values));
    if (!vals.length) vals.push(0, 1);
    const lo = zero ? 0 : Math.min(...vals), hi = Math.max(...vals);
    const f = frame({ w, height, n: labels.length, lo, hi, yFmt, xTicks });
    const cross = s("line", { y1: f.top, y2: f.top + f.ih, class: "cross", visibility: "hidden" });
    f.root.append(cross);
    for (const x of series) f.root.append(...path(x, f));
    const dots = series.map((x) => s("circle", { r: 4, fill: solid(x.color), class: "dot", visibility: "hidden" }));
    f.root.append(...dots);
    readout(f, labels.length, false, (i) => ({
      title: labels[i],
      rows: series.map((x) => ({ name: x.name, value: x.values[i] == null ? "–" : fmt(x.values[i]), color: x.color })),
    }), (i) => {
      cross.setAttribute("visibility", i < 0 ? "hidden" : "visible");
      if (i >= 0) { cross.setAttribute("x1", f.x(i)); cross.setAttribute("x2", f.x(i)); }
      dots.forEach((d, k) => {
        const v = i < 0 ? null : series[k].values[i];
        d.setAttribute("visibility", v == null ? "hidden" : "visible");
        if (v != null) { d.setAttribute("cx", f.x(i)); d.setAttribute("cy", f.y(v)); }
      });
    });
    return f.root;
  };
}

/** Power through one day, stacked by category, over a strip showing the price. `price` has one value per step. */
export const dayStack = (spec) =>
  zoomable(spec, drawDay, (o, cut) => ({ series: o.series.map((x) => part(x, cut)), price: cut(o.price) }));

function drawDay({ labels, series, price, full, yFmt, xTicks }) {
  return (w) => {
    const n = labels.length;
    const sums = labels.map((_, i) => series.reduce((a, x) => a + (x.values[i] || 0), 0));
    const f = frame({ w, height: 300, n, lo: 0, hi: Math.max(100, ...sums), yFmt, xTicks, band: true });
    const base = new Array(n).fill(0);
    for (const x of series) {
      const up = [], down = [];
      for (let i = 0; i < n; i++) {
        const a = f.left + i * f.step, b = a + f.step;
        const y0 = f.y(base[i]), y1 = f.y((base[i] += x.values[i] || 0));
        up.push(`${a.toFixed(1)},${y1.toFixed(1)}`, `${b.toFixed(1)},${y1.toFixed(1)}`);
        down.push(`${a.toFixed(1)},${y0.toFixed(1)}`, `${b.toFixed(1)},${y0.toFixed(1)}`);
      }
      f.root.append(s("path", { d: `M${up.join("L")}L${down.reverse().join("L")}Z`, fill: svgFill(x.color) }));
    }
    price.forEach((p, i) => {
      if (p == null) return;
      const cell = f.iw / n;
      f.root.append(s("rect", { x: f.left + i * cell, y: f.top + f.ih + 1, width: cell + 0.3, height: 5, class: p >= full ? "p-full" : "p-cheap" }));
    });
    const cross = s("line", { y1: f.top, y2: f.top + f.ih, class: "cross", visibility: "hidden" });
    f.root.append(cross);
    readout(f, n, true, (i) => {
      const rows = series.filter((x) => x.values[i] >= 1).reverse().map((x) => ({ name: x.name, value: yFmt(x.values[i]), color: x.color }));
      const p = price[i];
      rows.push({ name: "Total", value: yFmt(sums[i]) });
      if (p != null) rows.push({ name: "per kWh", value: `${p.toFixed(1)}p` });
      return { title: labels[i], rows };
    }, (i) => {
      cross.setAttribute("visibility", i < 0 ? "hidden" : "visible");
      if (i >= 0) { cross.setAttribute("x1", f.x(i)); cross.setAttribute("x2", f.x(i)); }
    });
    return f.root;
  };
}

/** Points with a fitted line. The nearest point answers, so nobody has to land on a dot. */
export function scatter({ points, curve, xFmt, yFmt, xName, yName, colors }) {
  return (w) => {
    const height = 300, left = 46, right = 12, top = 10, bottom = 40;
    const xt = niceTicks(Math.min(...points.map((p) => p.x)), Math.max(...points.map((p) => p.x)), 6);
    const yt = niceTicks(0, Math.max(...points.map((p) => p.y), ...(curve ? xt.map(curve) : [])));
    const x = (v) => left + ((v - xt[0]) / (xt.at(-1) - xt[0])) * (w - left - right);
    const y = (v) => height - bottom - (v / yt.at(-1)) * (height - top - bottom);
    const root = s("svg", { width: w, height, viewBox: `0 0 ${w} ${height}`, role: "img", tabindex: 0 });
    for (const t of yt) root.append(s("line", { x1: left, x2: w - right, y1: y(t), y2: y(t), class: t ? "grid" : "base" }), text(left - 6, y(t) + 4, yFmt(t), "axis", "end"));
    for (const t of xt) root.append(text(Math.min(x(t), w - 18), height - bottom + 16, xFmt(t)));
    root.append(text(left + (w - left - right) / 2, height - 6, xName));
    if (curve) root.append(s("path", { d: "M" + xt.flatMap((a, i) => i ? Array.from({ length: 10 }, (_, k) => xt[i - 1] + ((a - xt[i - 1]) * (k + 1)) / 10) : [a]).map((v) => `${x(v)},${y(curve(v))}`).join("L"), class: "line", stroke: colors.curve }));
    for (const p of points) root.append(s("circle", { cx: x(p.x), cy: y(p.y), r: p.flag ? 5.5 : 4, fill: p.flag ? colors.flag : colors.point, class: "dot" }));
    const ring = s("circle", { r: 8, class: "ring", visibility: "hidden" });
    root.append(ring);
    const order = points.map((_, i) => i).sort((a, b) => points[a].x - points[b].x);
    let at = -1;
    const show = (k, cx, cy) => {
      const p = points[k];
      ring.setAttribute("cx", x(p.x));
      ring.setAttribute("cy", y(p.y));
      ring.setAttribute("visibility", "visible");
      const rows = [{ name: yName, value: yFmt(p.y), color: p.flag ? colors.flag : colors.point }, { name: "outside", value: xFmt(p.x) }];
      if (curve) rows.push({ name: "expected", value: yFmt(curve(p.x)), color: colors.curve });
      showTip(cx, cy, p.label, rows);
    };
    root.addEventListener("pointermove", (e) => {
      const b = root.getBoundingClientRect(), px = e.clientX - b.left, py = e.clientY - b.top;
      const d = (p) => (x(p.x) - px) ** 2 + (y(p.y) - py) ** 2;
      show(points.reduce((m, p, i) => (d(p) < d(points[m]) ? i : m), 0), e.clientX, e.clientY);
    });
    const clear = () => { ring.setAttribute("visibility", "hidden"); hideTip(); };
    root.addEventListener("pointerleave", clear);
    root.addEventListener("blur", clear);
    root.addEventListener("keydown", (e) => {
      const move = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (!move) return;
      e.preventDefault();
      at = Math.max(0, Math.min(order.length - 1, at + move));
      const b = root.getBoundingClientRect(), p = points[order[at]];
      show(order[at], b.left + x(p.x), b.top + y(p.y));
    });
    return root;
  };
}

/** Grid of cells, darker for more. `rows` are [{label, values}]. */
export function heatmap({ rows, colLabel, colTicks, fmt, max, cell = 12 }) {
  return (w) => {
    const left = 66, top = 4, bottom = 22, n = rows[0].values.length;
    const cw = (w - left - 4) / n, ch = cell, height = top + rows.length * ch + bottom;
    const root = s("svg", { width: w, height, viewBox: `0 0 ${w} ${height}`, role: "img", tabindex: 0 });
    const gap = cw > 5 ? 1 : 0;
    rows.forEach((r, j) => {
      if (r.tick) root.append(text(left - 6, top + j * ch + ch / 2 + 4, r.tick, "axis", "end"));
      r.values.forEach((v, i) => {
        const level = v == null ? "none" : Math.min(7, Math.floor((8 * v) / max));
        root.append(s("rect", { x: left + i * cw, y: top + j * ch, width: cw - gap, height: ch - 1, class: `q-${level}` }));
      });
    });
    let last = -Infinity;
    for (const { i, label } of colTicks) {
      const px = left + (i + 0.5) * cw;
      if (px < last + 44) continue;
      root.append(text(px, height - 6, label));
      last = px;
    }
    const ring = s("rect", { width: cw, height: ch, class: "ring", visibility: "hidden" });
    root.append(ring);
    let ci = -1, cj = 0;
    const show = (i, j, cx, cy) => {
      if (i < 0 || i >= n || j < 0 || j >= rows.length) return clear();
      [ci, cj] = [i, j];
      ring.setAttribute("x", left + i * cw);
      ring.setAttribute("y", top + j * ch);
      ring.setAttribute("visibility", "visible");
      const v = rows[j].values[i];
      showTip(cx, cy, `${rows[j].label}, ${colLabel(i)}`, [{ name: "", value: v == null ? "No data" : fmt(v) }]);
    };
    const clear = () => { ring.setAttribute("visibility", "hidden"); hideTip(); };
    root.addEventListener("pointermove", (e) => {
      const b = root.getBoundingClientRect();
      show(Math.floor((e.clientX - b.left - left) / cw), Math.floor((e.clientY - b.top - top) / ch), e.clientX, e.clientY);
    });
    root.addEventListener("pointerleave", clear);
    root.addEventListener("blur", clear);
    root.addEventListener("keydown", (e) => {
      const m = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
      if (!m) return;
      e.preventDefault();
      const i = Math.max(0, Math.min(n - 1, ci + m[0])), j = Math.max(0, Math.min(rows.length - 1, cj + m[1]));
      const b = root.getBoundingClientRect();
      show(i, j, b.left + left + i * cw, b.top + top + j * ch);
    });
    return root;
  };
}

/** Ranked horizontal bars with the value written at the end. */
export function bars({ items, fmt }) {
  const max = Math.max(...items.map((x) => x.value), 1e-9);
  return () =>
    h("div", { class: "bars" }, items.map((x) => {
      const fill = h("span", { class: "bar-fill" });
      fill.style.width = `${Math.max(0.5, (72 * x.value) / max)}%`;
      paint(fill, x.color || "var(--c1)");
      return h("div", { class: "bar-row", title: x.hint || x.name }, h("span", { class: "bar-name" }, x.name), h("span", { class: "bar-track" }, fill, h("span", { class: "bar-value" }, fmt(x.value))));
    }));
}

/** One whole split into parts. The legend names them; blocks wide enough carry their value. */
export function segments({ parts, fmt }) {
  const shown = parts.filter((p) => p.value > 0);
  const sum = shown.reduce((a, p) => a + p.value, 0);
  return (w) => {
    const bar = h("div", { class: "segs", role: "img", "aria-label": shown.map((p) => `${p.name} ${fmt(p.value)}`).join(", ") });
    for (const p of shown) {
      const label = fmt(p.value), width = (w * p.value) / sum;
      const b = h("span", { class: `seg${p.darkText ? " dark-text" : ""}`, tabIndex: 0 }, width > label.length * 8 + 18 ? label : "");
      b.style.flexGrow = p.value / sum;
      paint(b, p.color);
      const show = (e) => {
        const box = b.getBoundingClientRect();
        showTip(e.clientX ?? box.left + box.width / 2, e.clientY ?? box.top, p.name, [{ name: `${Math.round((100 * p.value) / sum)}% of the total`, value: label, color: p.color }]);
      };
      b.addEventListener("pointermove", show);
      b.addEventListener("focus", show);
      b.addEventListener("pointerleave", hideTip);
      b.addEventListener("blur", hideTip);
      bar.append(b);
    }
    return bar;
  };
}

/** Names the colours. Where the chart can be redrawn without a series, clicking its name hides or shows it. */
function legend(items, plot) {
  const full = plot?.draw, hidden = new Set(items.filter((x) => x.off).map((x) => x.name));
  return h("ul", { class: "legend" }, items.map((x) => {
    const key = h("span", { class: x.line ? "key line-key" : "key" });
    paint(key, x.color);
    if (!full?.without) return h("li", {}, key, x.name);
    const b = h("button", { type: "button", "aria-pressed": String(!hidden.has(x.name)), title: "Click to hide or show", onclick: () => {
      if (hidden.has(x.name)) hidden.delete(x.name);
      else if (hidden.size < items.length - 1) hidden.add(x.name); // never all of them
      b.setAttribute("aria-pressed", String(!hidden.has(x.name)));
      plot.source = hidden.size ? full.without(hidden) : full;
      if (plot.refresh) plot.refresh();
      else { plot.draw = plot.source; redraw(plot); }
    } }, key, x.name);
    return h("li", {}, b);
  }));
}

function table({ head, rows }) {
  return h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, head.map((x) => h("th", { scope: "col" }, x)))), h("tbody", {}, rows.map((r) => h("tr", {}, r.map((x) => h("td", {}, x ?? "–")))))));
}
export { table };

function redraw(plot) {
  if (!plot.drawnAt) return;
  plot.replaceChildren(plot.draw(plot.drawnAt));
  plot.firstChild.setAttribute("aria-label", plot.label);
}

const watcher = new ResizeObserver((entries) => {
  for (const { target, contentRect } of entries) {
    const w = Math.floor(contentRect.width);
    if (w > 0 && w !== target.drawnAt) {
      target.drawnAt = w;
      redraw(target);
    }
  }
});

/**
 * A chart with its title, what it says, how to read it, and its numbers as a table.
 * `says` is the point in a sentence; `how` explains the chart and where its data comes from.
 */
export function card({ title, says, draw, keys, numbers, how, wide, empty }) {
  const box = h("section", { class: `card${wide ? " wide" : ""}` }, h("h3", {}, title), says && h("p", { class: "says" }, says));
  if (empty) {
    box.append(h("p", { class: "empty" }, empty));
  } else {
    const plot = h("div", { class: "plot" });
    plot.draw = plot.source = draw;
    if (keys?.length > 1) box.append(legend(keys, plot));
    // A series can start hidden, such as the car, which would flatten everything else.
    const off = new Set((keys ?? []).filter((k) => k.off).map((k) => k.name));
    if (off.size && draw.without && off.size < keys.length) plot.draw = plot.source = draw.without(off);
    plot.label = title;
    box.append(plot);
    if (draw.n >= 14) box.append(zoomControls(plot));
    watcher.observe(plot);
  }
  const foot = h("div", { class: "foot" });
  if (how) foot.append(h("details", {}, h("summary", {}, "How to read this"), [how].flat().map((p) => h("p", {}, p))));
  if (numbers && !empty) {
    const d = h("details", {}, h("summary", {}, "Show the numbers"));
    d.addEventListener("toggle", () => { if (d.open && !d.filled) { d.filled = true; d.append(table(numbers())); } });
    foot.append(d);
  }
  if (foot.childNodes.length) box.append(foot);
  return box;
}
