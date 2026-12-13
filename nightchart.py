"""Capture an interactive chart in headless Chromium and derive exact report values.

This module is self-contained: it injects an instrumentation script before the page's
own scripts, hover-sweeps the chart so tooltips appear, then parses every piece of
evidence (tooltip text, canvas text, chart-library data, network bodies, runtime JSON,
DOM titles/attributes/tables) and votes per date code.

Public entry point:
    capture_and_parse(url, run_dir, budget=180.0, headless=True) -> dict
"""

from __future__ import annotations

import asyncio
import collections
import json
import re
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- hooks

HOOKS_JS = r"""
(() => {
  if (window.__nc) return;
  const MAX_ENTRIES = 120000, MAX_TEXT = 200000;
  const log = [];
  const state = {log, frame: 0, m: 0, mx: -1, my: -1, phase: "load", shadows: [],
                 canvasEls: new Map(), dropped: 0};
  try { Object.defineProperty(window, "__nc", {value: state, enumerable: false}); }
  catch (e) { return; }
  let seq = 0;
  const now = () => Math.round(performance.now() * 10) / 10;
  const cut = (s) => (typeof s === "string" && s.length > MAX_TEXT ? s.slice(0, MAX_TEXT) : s);
  const push = (k, data) => {
    if (log.length >= MAX_ENTRIES) { state.dropped++; return; }
    log.push(Object.assign({i: seq++, t: now(), k, m: state.m, f: state.frame,
                            p: state.phase}, data));
  };
  const owner = (obj, name) => {
    let o = obj;
    while (o && !Object.prototype.hasOwnProperty.call(o, name)) o = Object.getPrototypeOf(o);
    return o;
  };
  const wrap = (obj, name, handler) => {
    try {
      const o = owner(obj, name);
      if (!o) return;
      const d = Object.getOwnPropertyDescriptor(o, name);
      if (!d || typeof d.value !== "function") return;
      const orig = d.value;
      d.value = new Proxy(orig, {apply: (target, self, args) => handler(target, self, args)});
      Object.defineProperty(o, name, d);
    } catch (e) {}
  };
  const bump = (e) => {
    state.m++;
    if (e && typeof e.clientX === "number") { state.mx = e.clientX; state.my = e.clientY; }
  };
  for (const type of ["pointermove", "mousemove", "pointerdown", "mousedown", "keydown",
                      "focusin", "wheel", "touchstart"]) {
    try { window.addEventListener(type, bump, {capture: true, passive: true}); } catch (e) {}
  }
  wrap(window, "requestAnimationFrame", (target, self, args) => {
    const cb = args[0];
    if (typeof cb !== "function") return Reflect.apply(target, self, args);
    return Reflect.apply(target, self, [function (ts) { state.frame++; return cb.call(this, ts); }]);
  });

  const canvasIds = new WeakMap();
  let nextCanvas = 0;
  const canvasId = (c) => {
    if (!c) return "";
    if (!canvasIds.has(c)) { const id = `${c.id || "canvas"}#${nextCanvas++}`; canvasIds.set(c, id); state.canvasEls.set(id, c); }
    return canvasIds.get(c);
  };
  const hookCanvas = (proto) => {
    if (!proto) return;
    for (const fn of ["fillText", "strokeText"]) {
      wrap(proto, fn, (target, ctx, args) => {
        try {
          const text = String(args[0]);
          const x = +args[1] || 0, y = +args[2] || 0;
          let tx = x, ty = y;
          if (ctx.getTransform) { const t = ctx.getTransform(); tx = t.a*x + t.c*y + t.e; ty = t.b*x + t.d*y + t.f; }
          const c = ctx.canvas;
          let cx = tx, cy = ty, pageX = tx, pageY = ty;
          if (c && c.getBoundingClientRect && c.width && c.height) {
            const r = c.getBoundingClientRect();
            if (r.width && r.height) {
              cx = tx * r.width / c.width; cy = ty * r.height / c.height;
              pageX = r.x + cx; pageY = r.y + cy;
            } else { pageX = r.x + tx; pageY = r.y + ty; }
          }
          push("ct", {s: text, x: Math.round(cx*10)/10, y: Math.round(cy*10)/10,
                       px: Math.round(pageX*10)/10, py: Math.round(pageY*10)/10,
                       cid: canvasId(c),
                       font: String(ctx.font || ""), align: String(ctx.textAlign || "")});
        } catch (e) {}
        return Reflect.apply(target, ctx, args);
      });
    }
  };
  hookCanvas(window.CanvasRenderingContext2D && CanvasRenderingContext2D.prototype);
  hookCanvas(window.OffscreenCanvasRenderingContext2D && OffscreenCanvasRenderingContext2D.prototype);

  const lastText = new WeakMap();
  const textOf = (el) => {
    if (!el) return "";
    try { const s = typeof el.innerText === "string" ? el.innerText : el.textContent; return (s || "").trim(); }
    catch (e) { return (el.textContent || "").trim(); }
  };
  const boxOf = (el) => {
    try {
      const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
      const vis = r.width > 0 && r.height > 0 && cs.visibility !== "hidden" &&
                  cs.display !== "none" && +cs.opacity > 0.05;
      return {tag: el.tagName,
              cls: String(typeof el.className === "string" ? el.className : (el.className && el.className.baseVal) || "").slice(0,120),
              vis, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)};
    } catch (e) { return {tag: el && el.tagName}; }
  };
  const containerText = (el) => {
    let best = "", node = el;
    for (let i = 0; i < 4 && node && node.nodeType === 1; i++) {
      if (/^(BODY|HTML)$/.test(node.tagName)) break;
      const s = textOf(node);
      if (s.length > 400) break;
      if (s) best = s;
      node = node.parentElement || (node.getRootNode && node.getRootNode().host) || null;
    }
    return best;
  };
  const observer = new MutationObserver((records) => {
    for (const rec of records) {
      const el = rec.target && (rec.target.nodeType === 1 ? rec.target : rec.target.parentElement);
      if (!el || /^(HTML|BODY|HEAD)$/.test(el.tagName)) continue;
      const s = textOf(el);
      if (!s || s.length > 1500) continue;
      if (rec.type === "attributes" && lastText.get(el) === s &&
          rec.attributeName !== "aria-label" && rec.attributeName !== "title") continue;
      lastText.set(el, s);
      push("mut", Object.assign({type: rec.type, attr: rec.attributeName || "", s,
                                 ps: containerText(el), mx: state.mx, my: state.my}, boxOf(el)));
    }
  });
  const observe = (root) => {
    try {
      observer.observe(root, {subtree: true, childList: true, characterData: true, attributes: true,
        attributeFilter: ["style","class","hidden","open","aria-hidden","aria-label","title",
                          "data-value","data-tooltip","data-tip","opacity","visibility","display"]});
    } catch (e) {}
  };
  observe(document);
  wrap(Element.prototype, "attachShadow", (target, el, args) => {
    const init = Object.assign({}, args[0] || {}, {mode: "open"});
    const root = Reflect.apply(target, el, [init]);
    state.shadows.push(root); observe(root); return root;
  });

  wrap(JSON, "parse", (target, self, args) => {
    const out = Reflect.apply(target, self, args);
    try { if (typeof args[0] === "string" && args[0].length > 15) push("json", {s: cut(args[0])}); } catch (e) {}
    return out;
  });
  wrap(window, "atob", (target, self, args) => {
    const out = Reflect.apply(target, self, args);
    try { if (typeof out === "string" && out.length > 15) push("atob", {s: cut(out)}); } catch (e) {}
    return out;
  });
  if (window.TextDecoder) {
    wrap(TextDecoder.prototype, "decode", (target, self, args) => {
      const out = Reflect.apply(target, self, args);
      try { if (typeof out === "string" && out.length > 15) push("decode", {s: cut(out)}); } catch (e) {}
      return out;
    });
  }
  if (window.SubtleCrypto) {
    wrap(SubtleCrypto.prototype, "decrypt", (target, self, args) => {
      const p = Reflect.apply(target, self, args);
      try {
        return p.then((buf) => { try { push("decrypt", {s: cut(new TextDecoder().decode(buf))}); } catch (e) {} return buf; });
      } catch (e) { return p; }
    });
  }
  if (window.Response) {
    wrap(Response.prototype, "text", (target, self, args) =>
      Reflect.apply(target, self, args).then((s) => {
        try { push("resp", {u: self.url, s: cut(s)}); } catch (e) {} return s;
      }));
    wrap(Response.prototype, "json", (target, self, args) =>
      Reflect.apply(target, self, args).then((j) => {
        try { push("resp", {u: self.url, s: cut(JSON.stringify(j))}); } catch (e) {} return j;
      }));
  }
  if (window.Worker) {
    const OrigWorker = window.Worker;
    try {
      window.Worker = new Proxy(OrigWorker, {
        construct(target, args, newTarget) {
          const w = Reflect.construct(target, args, newTarget);
          try { w.addEventListener("message", (e) => {
            try { push("worker", {s: cut(typeof e.data === "string" ? e.data : JSON.stringify(e.data))}); } catch (x) {}
          }); } catch (x) {}
          return w;
        },
      });
    } catch (e) {}
  }
})();
"""

# --------------------------------------------------------------------------- measure

MEASURE_JS = r"""
() => {
  const out = {boxes: [], labels: [], marks: [], text: "", canvases: 0, svgs: 0, libs: {}};
  out.text = (document.body && document.body.innerText || "").slice(0, 30000);
  out.title = document.title;
  out.canvases = document.querySelectorAll("canvas").length;
  out.svgs = document.querySelectorAll("svg").length;
  const visible = (el) => {
    try {
      const r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) return null;
      const cs = getComputedStyle(el);
      if (cs.visibility === "hidden" || cs.display === "none" || +cs.opacity < 0.05) return null;
      return r;
    } catch (e) { return null; }
  };
  const sel = "svg, canvas, .js-plotly-plot, [class*='chart'], [id*='chart'], [class*='plot'], [class*='graph'], [class*='viz']";
  const seen = new Set();
  for (const el of document.querySelectorAll(sel)) {
    const r = visible(el);
    if (!r) continue;
    const key = Math.round(r.x) + "," + Math.round(r.y) + "," + Math.round(r.width) + "," + Math.round(r.height);
    if (seen.has(key)) continue;
    seen.add(key);
    out.boxes.push({x: r.x, y: r.y, w: r.width, h: r.height, tag: el.tagName,
                    cls: String(el.className || "").slice(0, 100)});
  }
  // axis labels / date codes: any visible text element with a short string
  const tsel = "svg text, text, .tick text, .axis text, [class*='label'], [class*='tick'], [class*='axis']";
  for (const el of document.querySelectorAll(tsel)) {
    const s = (el.textContent || "").trim();
    if (!s || s.length > 40) continue;
    const r = visible(el);
    if (!r) continue;
    out.labels.push({s, x: r.x + r.width / 2, y: r.y + r.height / 2,
                     left: r.x, right: r.x + r.width, top: r.y, bottom: r.y + r.height});
    if (out.labels.length > 400) break;
  }
  // marks: data-bound shapes (SVG + HTML bars/cells)
  const msel = "svg rect, svg circle, svg ellipse, svg path, svg line, [data-value], [data-date], [data-x], [data-k], [class*='bar'], [class*='point'], [class*='dot'], [class*='mark'], [class*='cell'], [class*='segment'], [role='img']";
  for (const el of document.querySelectorAll(msel)) {
    const r = visible(el);
    if (!r) continue;
    if (r.width > 4000 || r.height > 4000) continue;
    if (r.width < 3 && r.height < 3) continue;
    out.marks.push({x: r.x + r.width / 2, y: r.y + r.height / 2, tag: el.tagName,
                    cls: String(el.className || "").slice(0, 60)});
    if (out.marks.length > 600) break;
  }
  // native tooltips: <svg><rect><title>D01: $71,344</title></rect></svg>
  out.titles = [];
  for (const t of document.querySelectorAll("svg title, title")) {
    const s = (t.textContent || "").trim();
    if (!s) continue;
    const p = t.parentElement;
    const r = p ? visible(p) : null;
    out.titles.push({s, x: r ? r.x + r.width / 2 : null, y: r ? r.y + r.height / 2 : null,
                     ptag: p ? p.tagName : null});
    if (out.titles.length > 800) break;
  }
  // reveal/load buttons and pager selects
  out.buttons = [];
  for (const b of document.querySelectorAll("button, [role='button'], a")) {
    const r = visible(b);
    if (!r) continue;
    const s = (b.innerText || b.textContent || "").trim();
    if (s && s.length < 40) out.buttons.push({s, id: b.id || "", cls: String(b.className || "").slice(0, 60)});
    if (out.buttons.length > 120) break;
  }
  out.selects = [];
  for (const sel of document.querySelectorAll("select")) {
    const r = visible(sel);
    if (!r) continue;
    out.selects.push({id: sel.id || "", name: sel.name || "", index: sel.selectedIndex, value: sel.value,
                      options: Array.from(sel.options).map(o => ({value: o.value, text: (o.text || "").trim()})).slice(0, 60)});
  }
  try {
    if (window.Chart && window.Chart.instances) {
      out.libs.chartjs = Object.values(window.Chart.instances).map(c => ({
        type: c.config && c.config.type,
        labels: c.data && c.data.labels,
        datasets: ((c.data && c.data.datasets) || []).map(d => ({label: d.label, data: d.data}))
      }));
    }
  } catch (e) { out.libs.chartjs_error = String(e); }
  try {
    if (window.echarts) {
      out.libs.echarts = [];
      for (const el of document.querySelectorAll("*")) {
        try { const inst = echarts.getInstanceByDom(el); if (inst) out.libs.echarts.push(inst.getOption()); } catch (e) {}
        if (out.libs.echarts.length > 8) break;
      }
    }
  } catch (e) { out.libs.echarts_error = String(e); }
  try {
    out.libs.plotly = [];
    for (const el of document.querySelectorAll(".js-plotly-plot")) {
      out.libs.plotly.push({data: el.data || [], layout: el.layout ? {xaxis: el.layout.xaxis, yaxis: el.layout.yaxis} : null});
    }
  } catch (e) { out.libs.plotly_error = String(e); }
  try {
    if (window.Highcharts) {
      out.libs.highcharts = [];
      for (const c of (Highcharts.charts || []).filter(Boolean)) {
        out.libs.highcharts.push(c.series.map(s => ({name: s.name, data: s.options.data,
          points: s.points ? s.points.map(p => ({name: p.name, x: p.x, y: p.y})) : null})));
      }
    }
  } catch (e) { out.libs.highcharts_error = String(e); }
  try {
    const bound = [];
    for (const el of document.querySelectorAll("svg *")) {
      if (el.__data__ !== undefined && bound.length < 600) bound.push(el.__data__);
    }
    if (bound.length) out.libs.d3_bound = bound;
  } catch (e) { out.libs.d3_error = String(e); }
  // tables and data attributes
  out.tables = [];
  for (const t of document.querySelectorAll("table")) {
    const rows = [];
    for (const tr of t.querySelectorAll("tr")) {
      const cells = Array.from(tr.querySelectorAll("th,td")).map(td => (td.innerText || "").trim());
      if (cells.length) rows.push(cells);
    }
    if (rows.length) out.tables.push(rows.slice(0, 400));
  }
  out.data_attrs = [];
  for (const el of document.querySelectorAll("*")) {
    const r = visible(el);
    if (!r) continue;
    const o = {};
    for (const a of el.attributes) {
      if (a.name.startsWith("data-") || a.name === "aria-label" || a.name === "title") {
        if (a.value && a.value.length < 300) o[a.name] = a.value;
      }
    }
    if (Object.keys(o).length) out.data_attrs.push(o);
    if (out.data_attrs.length > 500) break;
  }
  // assignment-looking visible text nodes
  out.visible_nodes = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let n, count = 0;
  while ((n = walker.nextNode()) && count < 3000) {
    const s = (n.nodeValue || "").trim();
    if (!s || s.length > 120) continue;
    const p = n.parentElement;
    const r = p ? visible(p) : null;
    if (!r) continue;
    out.visible_nodes.push({s, x: r.x, y: r.y});
    count++;
  }
  return out;
}
"""

HOOK_DUMP_JS = r"""
() => {
  const s = window.__nc;
  if (!s) return {logs: [], shadows: 0, dropped: 0};
  return {logs: s.log, shadows: s.shadows ? s.shadows.length : 0, dropped: s.dropped || 0,
          frames: s.frame || 0, moves: s.m || 0};
}
"""


async def _dump_hooks(page) -> list[dict]:
    try:
        snap = await page.evaluate(HOOK_DUMP_JS)
        return snap.get("logs") or []
    except Exception:
        return []


async def _dump_all_frames(page) -> tuple[list[dict], list[dict]]:
    frames_data: list[dict] = []
    logs: list[dict] = []
    for fr in page.frames:
        try:
            data = await fr.evaluate(MEASURE_JS)
            frames_data.append({"url": fr.url, "data": data})
        except Exception as e:
            frames_data.append({"url": fr.url, "error": str(e)[:200]})
        try:
            snap = await fr.evaluate(HOOK_DUMP_JS)
            for e in (snap.get("logs") or []):
                e["_frame"] = fr.url
                logs.append(e)
        except Exception:
            pass
    return frames_data, logs


def _union_box(boxes: list[dict]) -> dict | None:
    boxes = [b for b in boxes if b.get("w", 0) >= 120 and b.get("h", 0) >= 80]
    if not boxes:
        return None
    # prefer the largest single box; the sweep covers its whole area
    return max(boxes, key=lambda b: b["w"] * b["h"])


async def _activate_charts(page) -> int:
    """Click 'Load chart' / 'Show' / 'Reveal' style buttons that build the chart on demand."""
    pat = re.compile(r"load|show|reveal|start|open|display|draw|render|view|generate", re.I)
    skip = re.compile(r"next|prev|submit|save|log\s*out|logout|check|refresh|reload|sign|delete", re.I)
    clicks = 0
    for _ in range(6):
        clicked = False
        try:
            loc = page.locator("button, [role='button']")
            n = min(await loc.count(), 80)
        except Exception:
            break
        for i in range(n):
            try:
                b = loc.nth(i)
                if not await b.is_visible():
                    continue
                t = (await b.inner_text() or "").strip()
                if not t or not pat.search(t) or skip.search(t):
                    continue
                await b.click(timeout=2500)
                clicks += 1
                clicked = True
                await asyncio.sleep(0.8)
                break
            except Exception:
                continue
        if not clicked:
            break
    if clicks:
        try:
            await page.evaluate(r"""() => {
              const sel = "canvas, svg, .js-plotly-plot, [class*='chart'], [id*='chart']";
              let best = null, area = 0;
              for (const el of document.querySelectorAll(sel)) {
                const r = el.getBoundingClientRect();
                const a = r.width * r.height;
                if (a > area) { area = a; best = el; }
              }
              if (best && best.scrollIntoView) best.scrollIntoView({block: "center", inline: "center"});
            }""")
            await page.wait_for_timeout(600)
        except Exception:
            pass
    return clicks


async def _code_progress(logs: list[dict]) -> set[str]:
    # quick check using the D-pattern only; used to stop sweeping early
    rx = re.compile(r"(?<![A-Za-z0-9-])D\d{1,3}(?![A-Za-z0-9]|-[A-Za-z0-9])")
    found: set[str] = set()
    for e in logs:
        if e.get("k") in ("mut", "ct") and e.get("p") != "load":
            for m in rx.finditer(str(e.get("s") or "")):
                found.add(m.group(0))
    return found


async def _sweep(page, box: dict, labels: list[dict], marks: list[dict], hooks_get, budget_s: float, stop_after: set[str] | None) -> dict:
    import time as _t

    start = _t.time()
    vp = page.viewport_size or {"width": 1400, "height": 1000}
    vw, vh = float(vp["width"]), float(vp["height"])
    x0 = max(0.0, box["x"])
    y0 = max(0.0, box["y"])
    x1 = min(float(vw) - 2, box["x"] + box["w"])
    y1 = min(float(vh) - 2, box["y"] + box["h"])
    if x1 <= x0 or y1 <= y0:
        return {"moves": 0, "complete": False}

    moves = 0
    complete = False

    async def hover(x: float, y: float, dwell: float = 0.055) -> None:
        nonlocal moves
        if _t.time() - start > budget_s:
            return
        await page.mouse.move(x, y, steps=1)
        await asyncio.sleep(dwell)
        moves += 1

    async def complete_now() -> bool:
        if not stop_after:
            return False
        got = await _code_progress(await hooks_get())
        return bool(stop_after) and stop_after.issubset(got)

    # rows across the plot (index-mode tooltips and bars)
    for frac in (0.9, 0.78, 0.62, 0.45, 0.28):
        y = y0 + (y1 - y0) * frac
        steps = max(24, min(70, int((x1 - x0) / 12)))
        for i in range(steps + 1):
            x = x0 + (x1 - x0) * i / steps
            await hover(x, y)
            if moves % 25 == 0 and await complete_now():
                complete = True
                break
        if complete or _t.time() - start > budget_s:
            break
    # vertical passes through each axis label x
    if not complete:
        xset = sorted({round(l["x"], 1) for l in labels if x0 <= l["x"] <= x1})
        if not xset:
            xset = [x0 + (x1 - x0) * i / 24 for i in range(25)]
        for x in xset:
            for j in range(12, -1, -1):
                y = y0 + (y1 - y0) * j / 12
                await hover(x, y)
            if _t.time() - start > budget_s:
                break
        if await complete_now():
            complete = True
    # mark centres
    if not complete:
        for mk in marks[:180]:
            if not (x0 <= mk["x"] <= x1 and y0 <= mk["y"] <= y1):
                continue
            await hover(mk["x"], mk["y"], dwell=0.08)
            if _t.time() - start > budget_s:
                break
        if await complete_now():
            complete = True
    # slow dwell pass for codes still missing
    if not complete and stop_after:
        got = await _code_progress(await hooks_get())
        missing = stop_after - got
        if missing and _t.time() - start < budget_s:
            for i in range(0, 61):
                x = x0 + (x1 - x0) * i / 60
                await hover(x, y0 + (y1 - y0) * 0.86, dwell=0.16)
                if _t.time() - start > budget_s:
                    break
    return {"moves": moves, "complete": complete, "seconds": round(_t.time() - start, 1)}


async def _click_marks(page, box: dict, budget_s: float, max_clicks: int = 70) -> int:
    """Click mark centres so charts that reveal values on click produce their detail text."""
    import time as _t

    start = _t.time()
    clicks = 0
    try:
        data = await page.evaluate(MEASURE_JS)
    except Exception:
        return 0
    marks = [m for m in (data.get("marks") or [])
             if box["x"] - 6 <= m["x"] <= box["x"] + box["w"] + 6
             and box["y"] - 6 <= m["y"] <= box["y"] + box["h"] + 6]
    seen = set()
    uniq = []
    for m in marks:
        k = (round(m["x"] / 4), round(m["y"] / 4))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(m)
    for m in uniq[:max_clicks]:
        if _t.time() - start > budget_s:
            break
        try:
            await page.mouse.click(m["x"], m["y"])
            clicks += 1
            await asyncio.sleep(0.12)
        except Exception:
            break
    return clicks


async def _harvest(page, box: dict, take_snapshot, mark_budget: float = 8.0) -> int:
    """Snapshot the current visual state, click marks that reveal values, snapshot again."""
    await take_snapshot()
    clicks = await _click_marks(page, box, mark_budget, max_clicks=40)
    if clicks:
        await take_snapshot()
    return clicks


async def _step_selects(page, box: dict, hooks_get, budget_s: float, take_snapshot) -> int:
    """Step through <select> pagers and harvest each page."""
    import time as _t

    start = _t.time()
    changes = 0
    try:
        data = await page.evaluate(MEASURE_JS)
    except Exception:
        return 0
    for i, sel in enumerate((data.get("selects") or [])[:4]):
        opts = sel.get("options") or []
        if not (2 <= len(opts) <= 60):
            continue
        try:
            loc = page.locator(f"select#{sel['id']}") if sel.get("id") else page.locator("select").nth(i)
            if not await loc.count():
                continue
        except Exception:
            continue
        current = str(sel.get("value") or "")
        for idx, o in enumerate(opts[:24]):
            if _t.time() - start > budget_s:
                break
            if str(o.get("value")) == current:
                continue
            try:
                # index, not value: Playwright matches a bare string against option labels
                # too, which silently selects the neighbouring option on numeric pagers.
                await loc.select_option(index=idx)
                await asyncio.sleep(0.4)
                try:
                    now_val = await loc.evaluate("s => s.value")
                except Exception:
                    now_val = str(o.get("value"))
                if str(now_val) == current:
                    continue
                current = str(now_val)
                changes += 1
                try:
                    d2 = await page.evaluate(MEASURE_JS)
                    b2 = _union_box(d2.get("boxes") or []) or box
                except Exception:
                    b2 = box
                await _harvest(page, b2, take_snapshot, mark_budget=10.0)
            except Exception:
                continue
    return changes


async def _click_pagers(page, box: dict, hooks_get, budget_s: float, take_snapshot) -> int:
    """Click 'Next' pager controls until the visible date codes stop growing."""
    import time as _t

    clicks = 0
    start = _t.time()
    patterns = re.compile(r"^(next|next\s*[›»>→]|[›»>→]|next page|more|→)$", re.I)
    prev_codes = await _code_progress(await hooks_get())
    stall = 0
    for _round in range(12):
        if _t.time() - start > budget_s or stall >= 2:
            break
        clicked = False
        try:
            btns = page.locator("button, a, [role='button'], [class*='pager'] button, [class*='next']")
            count = min(await btns.count(), 120)
        except Exception:
            break
        for i in range(count):
            try:
                b = btns.nth(i)
                if not await b.is_visible():
                    continue
                txt = (await b.inner_text() or "").strip()
                if not patterns.match(txt):
                    continue
                if not await b.is_enabled():
                    continue
                await b.click(timeout=3000)
                clicks += 1
                clicked = True
                await asyncio.sleep(0.45)
                break
            except Exception:
                continue
        if not clicked:
            break
        try:
            data = await page.evaluate(MEASURE_JS)
            new_box = _union_box(data.get("boxes") or []) or box
            await _harvest(page, new_box, take_snapshot, mark_budget=6.0)
            # a short hover pass keeps canvas tooltips working across pages
            left = max(0.0, min(6.0, budget_s - (_t.time() - start)))
            if left > 2:
                await _sweep(page, new_box, data.get("labels") or [], data.get("marks") or [],
                             hooks_get, left, None)
                await take_snapshot()
        except Exception:
            pass
        now_codes = await _code_progress(await hooks_get())
        if len(now_codes) <= len(prev_codes):
            stall += 1
        else:
            stall = 0
        prev_codes = now_codes
    return clicks


async def capture_and_parse(url: str, run_dir: Path, budget: float = 180.0, headless: bool = True) -> dict:
    from playwright.async_api import async_playwright

    run_dir.mkdir(parents=True, exist_ok=True)
    network: list[dict] = []
    captured: dict[str, Any] = {"url": url, "network": [], "frames": [], "logs": [], "sweep": {}}

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless, args=["--disable-dev-shm-usage"])
        context = await browser.new_context(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
        await context.add_init_script(HOOKS_JS)
        page = await context.new_page()

        async def on_response(resp):
            try:
                rt = resp.request.resource_type
                if rt not in ("xhr", "fetch", "document", "script"):
                    return
                if any(h in resp.url for h in ("cdn.", "googleapis", "jsdelivr", "unpkg", "cdnjs", "skypack", "sentry")):
                    return
                ct = (resp.headers.get("content-type") or "").lower()
                if not any(k in ct for k in ("json", "javascript", "csv", "text/plain", "html")):
                    return
                body = await resp.text()
                if len(body) > 3_000_000:
                    return
                network.append({"url": resp.url.split("?")[0], "status": resp.status,
                                "ctype": ct, "body": body[:1_500_000]})
            except Exception:
                pass

        page.on("response", lambda r: asyncio.create_task(on_response(r)))

        nav = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        captured["nav_status"] = nav.status if nav else None
        try:
            await page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        await page.wait_for_timeout(1500)

        # some charts only appear after a "Load chart" / "Reveal" button
        captured["activated"] = await _activate_charts(page)

        # scroll the chart into view, then measure
        try:
            await page.evaluate(r"""() => {
              const sel = "canvas, svg, .js-plotly-plot, [class*='chart'], [id*='chart']";
              let best = null, area = 0;
              for (const el of document.querySelectorAll(sel)) {
                const r = el.getBoundingClientRect();
                const a = r.width * r.height;
                if (a > area) { area = a; best = el; }
              }
              if (best && best.scrollIntoView) best.scrollIntoView({block: "center", inline: "center"});
            }""")
            await page.wait_for_timeout(500)
        except Exception:
            pass

        async def hooks_get():
            return await _dump_hooks(page)

        snapshots: list[list[dict]] = []

        async def take_snapshot():
            fd, _lg = await _dump_all_frames(page)
            snapshots.append(fd)
            return fd

        frames_pre = await take_snapshot()
        main = frames_pre[0]["data"] if frames_pre and "data" in frames_pre[0] else {}
        box = _union_box(main.get("boxes") or [])
        if box is None:
            box = {"x": 0, "y": 0, "w": 1400, "h": 800}
        labels = main.get("labels") or []
        marks = main.get("marks") or []

        # expected D-codes from initial labels (e.g., D01..D31 on the axis)
        expected: set[str] = set()
        for l in labels:
            m = re.fullmatch(r"D\s*0*(\d{1,3})", str(l.get("s") or "").strip(), re.I)
            if m:
                expected.add(f"D{int(m.group(1)):02d}")
        if expected:
            nums = sorted(int(c[1:]) for c in expected)
            expected = {f"D{n:02d}" for n in range(min(nums), max(nums) + 1)}

        try:
            await page.evaluate("() => { if (window.__nc) window.__nc.phase = 'sweep'; }")
        except Exception:
            pass

        sweep = await _sweep(page, box, labels, marks, hooks_get,
                            max(15.0, min(budget * 0.4, 90.0)), expected or None)
        await take_snapshot()
        pager_clicks = 0
        select_changes = 0
        mark_clicks = 0
        got = await _code_progress(await hooks_get())
        incomplete = ((expected and not expected.issubset(got))
                      or (not expected and len(got) < 3)
                      or not sweep.get("complete"))
        remaining = max(8.0, budget - sweep.get("seconds", 0) - 8.0)
        if incomplete and remaining > 8:
            mark_clicks = await _click_marks(page, box, min(remaining * 0.25, 35.0))
            await asyncio.sleep(0.2)
            await take_snapshot()
        # controls are always worth trying: a chart can hide extra pages behind them
        try:
            controls = await page.evaluate(MEASURE_JS)
        except Exception:
            controls = {}
        has_select = any(2 <= len(s.get("options") or []) <= 60 for s in (controls.get("selects") or []))
        has_pager = any(re.search(r"next|[›»>→]", str(b.get("s") or ""), re.I) for b in (controls.get("buttons") or []))
        spent = sweep.get("seconds", 0)
        left = max(8.0, budget - spent - 8.0)
        if has_select:
            select_changes = await _step_selects(page, box, hooks_get, left * 0.6, take_snapshot)
        left = max(6.0, budget - (spent + select_changes * 2.0) - 6.0)
        if has_pager:
            pager_clicks = await _click_pagers(page, box, hooks_get, left * 0.8, take_snapshot)
        captured["sweep"] = {**sweep, "pager_clicks": pager_clicks,
                             "select_changes": select_changes, "mark_clicks": mark_clicks}

        shots = []
        try:
            shot = run_dir / "chart.png"
            await page.screenshot(path=str(shot), full_page=True)
            shots.append(shot.name)
        except Exception:
            pass
        try:
            el = page.locator("canvas, svg, .js-plotly-plot").first
            if await el.count():
                await el.screenshot(path=str(run_dir / "chart_only.png"))
                shots.append("chart_only.png")
        except Exception:
            pass
        captured["screenshots"] = shots

        frames_post, logs = await _dump_all_frames(page)
        # every page/state we visited can hold evidence (SVG <title>s change per page),
        # so keep them all, deduped on content.
        flat: list[dict] = []
        seen_frames: set[str] = set()
        for snap in snapshots:
            for fr in snap:
                key = json.dumps(fr, sort_keys=True, default=str)
                if key in seen_frames:
                    continue
                seen_frames.add(key)
                flat.append(fr)
        captured["frames"] = flat
        captured["logs"] = logs
        captured["network"] = network

        try:
            html = await page.content()
            (run_dir / "page.html").write_text(html, encoding="utf-8", errors="ignore")
        except Exception:
            pass

        await context.close()
        await browser.close()

    (run_dir / "capture.json").write_text(
        json.dumps({k: v for k, v in captured.items() if k != "network"}, ensure_ascii=False),
        encoding="utf-8")
    (run_dir / "network.json").write_text(json.dumps(network, ensure_ascii=False)[:4_000_000], encoding="utf-8")

    parsed = parse_capture(captured)
    (run_dir / "candidates.json").write_text(json.dumps(parsed, indent=2, ensure_ascii=False), encoding="utf-8")
    return parsed


# --------------------------------------------------------------------------- parsing

CODE_PATTERNS = [
    ("D-number", r"D\d{1,3}"),
    ("ISO date", r"\d{4}-\d{2}-\d{2}"),
    ("Month day", r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2}"),
    ("Day n", r"Day ?\d{1,3}"),
    ("m/d", r"\d{1,2}/\d{1,2}"),
]

REV_RE = re.compile(r"rev|sales|income|turnover|earning|gmv|takings", re.I)
OTHER_RE = re.compile(
    r"cost|expense|spend|profit|margin|target|goal|forecast|budget|plan|units?\b|orders?\b|qty|quantit|"
    r"visit|user|session|click|view|count|rate|pct|percent|%|avg|average|mean|median|change|delta|"
    r"growth|diff|\bvs\b|index|rank|share|total|cumul|running|ytd|mtd|refund|return", re.I)
NUM_RE = re.compile(
    r"(?P<cur>US\$|\$|USD|₹|Rs\.?|INR|€|£)?\s?(?P<num>[-−]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[-−]?\d+(?:\.\d+)?)"
    r"(?P<suf>\s?(?:[kKmM]|bn|BN|B)(?![A-Za-z]))?(?P<cur2>\s?(?:USD|dollars))?(?P<pct>\s?%)?")
ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)


def _code_regex(body: str) -> re.Pattern:
    return re.compile(rf"(?<![A-Za-z0-9-]){body}(?![A-Za-z0-9]|-[A-Za-z0-9])")


CODE_RES = [(name, _code_regex(body)) for name, body in CODE_PATTERNS]
SOURCE_WEIGHT = {"tooltip": 5.0, "dom-title": 4.0, "library": 3.0, "element-data": 3.0,
                 "runtime": 2.0, "network": 2.0, "globals": 2.0, "labels": 2.0,
                 "dom-attr": 1.5, "dom-table": 1.0, "dom-text": 0.7}


def normalize(text: str) -> str:
    text = str(text).translate(ZERO_WIDTH)
    text = re.sub(r"(?<=\d)[\u00a0\u2009\u202f\u2007\u2002 ](?=\d{3}(?!\d))", ",", text)
    text = text.replace("\u00a0", " ").replace("\u2009", " ").replace("\u202f", " ").replace("−", "-")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    return re.sub(r"<[^>]{1,200}>", " ", text)


def segments(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[\n\r]+|\s[|·•;]\s|\s[–—-]\s|\t", text) if s.strip()]


def _scale(num: float, suffix: str | None) -> float:
    return num * {"k": 1e3, "m": 1e6, "b": 1e9, "bn": 1e9}.get((suffix or "").strip().lower(), 1)


def pick_value(text: str, code_re: re.Pattern) -> tuple[int, bool] | None:
    stripped = code_re.sub(" ", text)
    cands = []
    for seg in segments(stripped):
        rev = bool(REV_RE.search(seg))
        other = bool(OTHER_RE.search(seg)) and not rev
        for m in NUM_RE.finditer(seg):
            if m.group("pct"):
                continue
            raw = m.group("num").replace(",", "").replace("−", "-")
            if raw.startswith("-"):
                continue
            try:
                num = float(raw)
            except ValueError:
                continue
            cur = bool(m.group("cur") or m.group("cur2"))
            digits = len(re.sub(r"\D", "", raw.split(".")[0]))
            if not cur and digits < 3:
                continue
            cands.append({"value": _scale(num, m.group("suf")), "cur": cur,
                          "suf": bool((m.group("suf") or "").strip()), "rev": rev, "other": other})
    if not cands:
        return None
    revs = [c for c in cands if c["rev"]]
    pool = revs or [c for c in cands if not c["other"]]
    if not pool:
        return None
    pool = [c for c in pool if c["cur"]] or pool
    if len({round(c["value"]) for c in pool}) > 1 and not revs:
        return None
    best = pool[0]
    return round(best["value"]), best["suf"]


def pairs_in_text(text: str, code_re: re.Pattern) -> list[tuple[str, int, bool]]:
    """Pair each date code with the value written next to it.

    Values are read from the text between one code and the next, so any separator
    works ("D01: $1,234", "D01 · Revenue $1,234 · Visitors 17", "D01 | 1234").
    """
    if not text:
        return []
    text = normalize(text)
    matches = list(code_re.finditer(text))
    if not matches:
        return []
    codes = list(dict.fromkeys(m.group(0) for m in matches))
    if len(codes) == 1:
        v = pick_value(text, code_re)
        return [(codes[0], *v)] if v else []

    chunks: list[tuple[str, str, str]] = []  # (code, before, after)
    for i, m in enumerate(matches):
        before = text[matches[i - 1].end():m.start()] if i else text[:m.start()]
        after = text[m.end():matches[i + 1].start()] if i + 1 < len(matches) else text[m.end():]
        chunks.append((m.group(0), before[-800:], after[:800]))

    out = []
    seen: set[str] = set()
    pending: list[tuple[str, str]] = []  # codes with no value after them
    for code, before, after in chunks:
        if code in seen:
            continue
        v = pick_value(after, code_re)
        if v:
            seen.add(code)
            out.append((code, *v))
        else:
            pending.append((code, before))
    # value may be written before the code ("Revenue $1,234 on D01")
    for code, before in pending:
        if code in seen:
            continue
        v = pick_value(before, code_re)
        if v:
            seen.add(code)
            out.append((code, *v))
    return out


def tooltip_blobs(logs: list[dict]) -> list[str]:
    blobs: list[str] = []
    groups: dict[tuple, list[str]] = collections.defaultdict(list)
    for e in logs:
        if e.get("k") != "mut" or e.get("p") == "load" or e.get("tag") in ("HTML", "BODY", "HEAD"):
            continue
        s, ps = e.get("s") or "", e.get("ps") or ""
        if len(s) > 600:
            continue
        blobs.append(ps or s)
        if ps and s and s != ps:
            blobs.append(s)
        groups[(e.get("f"), e.get("m"))].append(s)
    for texts in groups.values():
        joined = "\n".join(dict.fromkeys(t for t in texts if t))
        if joined:
            blobs.append(joined)

    ct = [e for e in logs if e.get("k") == "ct"]

    def sig(e):
        return (e.get("s"), round(e.get("x", 0)), round(e.get("y", 0)), e.get("cid"))

    draw_groups: dict[tuple, list[dict]] = collections.defaultdict(list)
    for e in ct:
        if e.get("p") != "load":
            draw_groups[(e.get("f"), e.get("cid"), e.get("m"))].append(e)
    freq: collections.Counter = collections.Counter()
    for g in draw_groups.values():
        for s in {sig(e) for e in g}:
            freq[s] += 1
    n = len(draw_groups)
    static = {s for s, c in freq.items() if c > 0.5 * n} if n >= 4 else {sig(e) for e in ct if e.get("p") == "load"}
    for g in draw_groups.values():
        new = [e for e in sorted(g, key=lambda e: e.get("i", 0)) if sig(e) not in static]
        if new:
            blobs.append("\n".join(dict.fromkeys(e.get("s", "") for e in new)))
    return blobs


def choose_code_re(texts: list[str]) -> tuple[str, re.Pattern]:
    best = (0, CODE_PATTERNS[0][0], CODE_RES[0][1])
    for idx, (name, rx) in enumerate(CODE_RES):
        found = set()
        for t in texts:
            for code, _v, approx in pairs_in_text(t, rx):
                if not approx:
                    found.add(code)
        if len(found) > best[0]:
            best = (len(found), name, rx)
    return best[1], best[2]


def _walk_pairs(obj: Any, code_re: re.Pattern, out: dict[str, collections.Counter], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(obj, dict):
        # {code: number} or {code: {value: number}}
        for k, v in obj.items():
            ks = str(k)
            if code_re.fullmatch(ks):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    out[ks][int(round(v))] += 1
                elif isinstance(v, dict):
                    for key in ("revenue", "value", "y", "amount", "sales"):
                        if isinstance(v.get(key), (int, float)) and not isinstance(v.get(key), bool):
                            out[ks][int(round(v[key]))] += 1
                            break
        # Chart.js form {labels:[codes...], datasets:[{label, data:[numbers...]}]}
        labels = obj.get("labels")
        if isinstance(labels, list) and labels and all(
                isinstance(x, str) and code_re.fullmatch(str(x)) for x in labels[:200]):
            datasets = obj.get("datasets")
            if isinstance(datasets, list):
                for ds in datasets:
                    if isinstance(ds, dict) and isinstance(ds.get("data"), list):
                        name = str(ds.get("label") or "")
                        if OTHER_RE.search(name) and not REV_RE.search(name):
                            continue
                        vals = ds["data"]
                        if len(vals) == len(labels):
                            for c, n in zip(labels, vals):
                                if isinstance(n, (int, float)) and not isinstance(n, bool):
                                    out[str(c)][int(round(n))] += 1
                    elif isinstance(ds, list) and len(ds) == len(labels):
                        for c, n in zip(labels, ds):
                            if isinstance(n, (int, float)) and not isinstance(n, bool):
                                out[str(c)][int(round(n))] += 1

        # ECharts form {xAxis:[{data:[codes...]}], series:[{name, data:[...]}]}
        xa, ser = obj.get("xAxis"), obj.get("series")
        if isinstance(ser, list) and isinstance(xa, list):
            cats: list = []
            for ax in xa:
                if isinstance(ax, dict) and isinstance(ax.get("data"), list):
                    cats = ax["data"]
                    break
            for s in ser:
                if not isinstance(s, dict) or not isinstance(s.get("data"), list):
                    continue
                name = str(s.get("name") or "")
                if OTHER_RE.search(name) and not REV_RE.search(name):
                    continue
                vals = s["data"]
                for i, item in enumerate(vals[:2000]):
                    cat = None
                    num = None
                    if isinstance(item, dict):
                        num = item.get("value")
                        cat = item.get("name")
                    elif isinstance(item, (int, float)) and not isinstance(item, bool):
                        num = item
                        cat = cats[i] if i < len(cats) else None
                    elif isinstance(item, list) and len(item) == 2:
                        cat, num = item[0], item[1]
                    if cat is None or not isinstance(num, (int, float)) or isinstance(num, bool):
                        continue
                    if code_re.fullmatch(str(cat)):
                        out[str(cat)][int(round(num))] += 1

        # axis-array form {x:[codes...], y:[numbers...]}
        lists = {k: v for k, v in obj.items() if isinstance(v, list)}
        codes_lists = [(k, v) for k, v in lists.items()
                       if v and all(isinstance(x, str) and code_re.fullmatch(str(x)) for x in v[:200])]
        num_lists = [(k, v) for k, v in lists.items()
                     if v and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v[:200])]
        for _, cv in codes_lists:
            for _, nv in num_lists:
                if len(cv) == len(nv):
                    for c, n in zip(cv, nv):
                        out[str(c)][int(round(n))] += 1
        # arrays of point objects {date/code/x, revenue/value/y}
        for k in ("points", "data", "series", "values", "items", "rows"):
            v = obj.get(k)
            if isinstance(v, list):
                for item in v[:2000]:
                    if isinstance(item, dict):
                        code = None
                        for ck in ("date", "code", "day", "x", "name", "label", "category"):
                            if ck in item and code_re.fullmatch(str(item[ck])):
                                code = str(item[ck])
                                break
                        if code:
                            for vk in ("revenue", "value", "y", "amount", "sales", "total"):
                                if isinstance(item.get(vk), (int, float)) and not isinstance(item.get(vk), bool):
                                    out[code][int(round(item[vk]))] += 1
                                    break
        for v in obj.values():
            _walk_pairs(v, code_re, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj[:2000]:
            _walk_pairs(v, code_re, out, depth + 1)


def _json_chunks(text: str) -> list[Any]:
    """Parse the text as JSON or extract balanced JSON objects/arrays embedded in it."""
    if not text or not isinstance(text, str):
        return []
    text = text.strip()
    if text[:1] in "[{":
        try:
            return [json.loads(text)]
        except Exception:
            pass
    out = []
    for m in re.finditer(r"[\[{]", text):
        start = m.start()
        depth = 0
        in_str = False
        esc = False
        for i in range(start, min(len(text), start + 400000)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if depth == 0:
                    try:
                        out.append(json.loads(text[start:i + 1]))
                    except Exception:
                        pass
                    break
        if len(out) >= 30:
            break
    return out


ASSIGN_RES = [
    (5, re.compile(r"assignment(?:[\s_-]*id)?\s*[:#=]\s*[\"'“”‘’`]?([A-Za-z0-9][A-Za-z0-9._:/-]{2,80})", re.I)),
    (4, re.compile(r"assignment(?:[\s_-]*id)?\s+(?:is\s+)?[\"'“”‘’`]?([A-Za-z0-9][A-Za-z0-9._:/-]{2,80})", re.I)),
    (3, re.compile(r"(?:chart|report|task|puzzle|dataset|challenge)[\s_-]*(?:id|code)\s*[:#=]\s*[\"'“”‘’`]?([A-Za-z0-9][A-Za-z0-9._:/-]{2,80})", re.I)),
    (2, re.compile(r"\bID\s*[:#=]\s*[\"'“”‘’`]?([A-Za-z0-9][A-Za-z0-9._:/-]{2,80})")),
]
ASSIGN_KEY = re.compile(r"^(?:assignment(?:_?id)?|assignmentId|chart_?id|chartId|report_?id|reportId)$", re.I)
STOP = {"the", "and", "with", "your", "this", "that", "shown", "from", "for", "id", "ids",
        "values", "value", "json", "object", "date", "dates", "extract"}


def _plausible_id(tok: str) -> str | None:
    tok = tok.strip().rstrip(".:,;-_/)")
    if tok.lower() in STOP or len(tok) < 3:
        return None
    if re.search(r"\d", tok) or ("-" in tok and len(tok) >= 5) or (tok.isupper() and len(tok) >= 5):
        return tok
    return None


def find_assignments(visible_texts: list[str], hidden_texts: list[str], json_sources: list[Any]) -> list[str]:
    best: dict[str, dict[str, float]] = collections.defaultdict(lambda: {"visible": 0.0, "hidden": 0.0, "json": 0.0, "hits": 0.0})
    for kind, texts in (("visible", visible_texts), ("hidden", hidden_texts)):
        for text in texts:
            if not text:
                continue
            text = normalize(text)
            for score, rx in ASSIGN_RES:
                for m in rx.finditer(text):
                    tok = _plausible_id(m.group(1))
                    if tok:
                        rec = best[tok]
                        rec[kind] = max(rec[kind], score)
                        if kind == "visible":
                            rec["hits"] += 1

    def walk(o, depth=0):
        if depth > 10:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if ASSIGN_KEY.match(str(k)) and isinstance(v, (str, int)) and not isinstance(v, bool):
                    tok = _plausible_id(str(v))
                    if tok:
                        best[tok]["json"] = 1.0
                walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o[:2000]:
                walk(v, depth + 1)

    for j in json_sources:
        walk(j)
    ranked = sorted(best.items(), key=lambda kv: -(
        3 * kv[1]["visible"] + 0.5 * kv[1]["hidden"] + 2 * kv[1]["json"] + 0.01 * min(kv[1]["hits"], 50)))
    return [tok for tok, _ in ranked]


def expected_codes(codes: set[str]) -> set[str] | None:
    parts = [re.fullmatch(r"([A-Za-z_-]*?)(\d+)", c) for c in codes]
    if len(codes) < 3 or not all(parts):
        return None
    prefixes = {m.group(1) for m in parts}
    widths = {len(m.group(2)) for m in parts if m.group(2).startswith("0")} or {0}
    if len(prefixes) != 1 or len(widths) != 1:
        return None
    prefix, width = prefixes.pop(), widths.pop()
    nums = [int(m.group(2)) for m in parts]
    if max(nums) - min(nums) > 400:
        return None
    return {f"{prefix}{n:0{width}d}" if width else f"{prefix}{n}" for n in range(min(nums), max(nums) + 1)}


def natural_key(code: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", code)]


def parse_capture(cap: dict) -> dict:
    logs = cap.get("logs") or []
    frames = [f.get("data") or {} for f in (cap.get("frames") or []) if "data" in f]
    frames = [f for f in frames if isinstance(f, dict)]

    blobs = tooltip_blobs(logs)
    code_name, code_re = choose_code_re(blobs)
    tip_votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    tip_approx: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for t in blobs:
        for code, value, is_approx in pairs_in_text(t, code_re):
            (tip_approx if is_approx else tip_votes)[code][value] += 1

    # Tooltips that show a bare value ("$43,404") carry no date code. Attribute them
    # to the axis label nearest to where the pointer was.
    axis_points: list[tuple[str, float]] = []
    for fr in frames:
        for el in (fr.get("labels") or []) + (fr.get("visible_nodes") or []):
            s = str(el.get("s") or "").strip()
            m = re.fullmatch(r"[A-Za-z]{1,3}\s*0*(\d{1,3})", s)
            if m and "x" in el:
                axis_points.append((f"D{int(m.group(1)):02d}", float(el.get("x") or 0)))
    for e in logs:
        if e.get("p") != "load":
            continue
        s = str(e.get("s") or "").strip()
        m = re.fullmatch(r"[A-Za-z]{1,3}\s*0*(\d{1,3})", s)
        if m and (e.get("px") is not None or e.get("x") is not None):
            axis_points.append((f"D{int(m.group(1)):02d}", float(e.get("px", e.get("x")) or 0)))
    if tip_votes:
        known = set(tip_votes)
        axis_points = [p for p in axis_points if p[0] not in known] or axis_points
    orphan_votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    if axis_points:
        best_axis: dict[str, float] = {}
        for c, px in axis_points:
            best_axis[c] = px if c not in best_axis else (best_axis[c] + px) / 2
        axis_points = list(best_axis.items())
        seen_orphan: set[tuple] = set()
        for e in logs:
            if e.get("k") != "mut" or e.get("p") == "load":
                continue
            anchor = e.get("mx")
            if anchor is None and e.get("x") is not None:
                anchor = float(e["x"]) + float(e.get("w") or 0) / 2
            if anchor is None:
                continue
            for text in (e.get("s") or "", e.get("ps") or ""):
                text = str(text or "")
                if not text or len(text) > 500 or code_re.search(text):
                    continue
                v = pick_value(text, code_re)
                if not v:
                    continue
                code, dist = min(((c, abs(px - float(anchor))) for c, px in axis_points), key=lambda t: t[1])
                if dist > 60:
                    continue
                key = (code, v[0], round(float(anchor) / 8))
                if key in seen_orphan:
                    continue
                seen_orphan.add(key)
                orphan_votes[code][v[0]] += 1

    # ---- structured data sources -----------------------------------------
    data_sources: list[tuple[str, Any]] = []
    visible_texts: list[str] = []
    hidden_texts: list[str] = []
    for i, fr in enumerate(frames):
        for name, lib in (fr.get("libs") or {}).items():
            if not name.endswith("_error") and lib:
                data_sources.append(("library", lib))
        for el in fr.get("labels") or []:
            visible_texts.append(str(el.get("s") or ""))
        for node in fr.get("visible_nodes") or []:
            visible_texts.append(str(node.get("s") or ""))
        visible_texts.append(str(fr.get("text") or ""))
        for attrs in fr.get("data_attrs") or []:
            hidden_texts.append(" ".join(str(v) for v in attrs.values()))
        for t in fr.get("titles") or []:
            visible_texts.append(str(t.get("s") or ""))
        for table in fr.get("tables") or []:
            for row in table:
                visible_texts.append(" | ".join(str(c) for c in row))
    # Text a person can see on the page or painted on a canvas (titles often carry the assignment ID).
    for e in logs:
        if e.get("k") == "ct" or (e.get("k") == "mut" and e.get("vis")):
            s = str(e.get("s") or "").strip()
            if s:
                visible_texts.append(s)
    for nr in cap.get("network") or []:
        body = nr.get("body") or ""
        ctype = str(nr.get("ctype") or "").lower()
        # Full HTML pages often embed decoy JSON; real chart data comes from XHR/fetch JSON/CSV.
        if "html" in ctype:
            continue
        for j in _json_chunks(body):
            data_sources.append(("network", j))
    for e in logs:
        if e.get("k") in ("json", "atob", "decode", "decrypt", "resp", "worker"):
            for j in _json_chunks(e.get("s") or ""):
                data_sources.append(("runtime", j))

    mined_by_source: dict[str, dict[str, collections.Counter]] = {
        "library": collections.defaultdict(collections.Counter),
        "element-data": collections.defaultdict(collections.Counter),
        "runtime": collections.defaultdict(collections.Counter),
        "network": collections.defaultdict(collections.Counter),
        "globals": collections.defaultdict(collections.Counter),
    }
    for kind, obj in data_sources:
        bucket = mined_by_source.get(kind) or mined_by_source["network"]
        _walk_pairs(obj, code_re, bucket)

    # DOM title/attr/table/text votes
    title_votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    attr_votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    table_votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    text_votes: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for fr in frames:
        for t in fr.get("titles") or []:
            for code, val, approx in pairs_in_text(str(t.get("s") or ""), code_re):
                if not approx:
                    title_votes[code][val] += 1
        for table in fr.get("tables") or []:
            for row in table:
                joined = " | ".join(str(c) for c in row)
                for code, val, approx in pairs_in_text(joined, code_re):
                    if not approx:
                        table_votes[code][val] += 1
        for attrs in fr.get("data_attrs") or []:
            for a, v in attrs.items():
                for code, val, approx in pairs_in_text(f"{a}:{v}", code_re):
                    if not approx:
                        (title_votes if a in ("title", "data-tooltip", "data-tip") else attr_votes)[code][val] += 1
        for node in fr.get("visible_nodes") or []:
            for code, val, approx in pairs_in_text(str(node.get("s") or ""), code_re):
                if not approx:
                    text_votes[code][val] += 1

    # ---- weighted vote ---------------------------------------------------
    def votes_to_map(v):
        return {c: cnt.most_common(1)[0][0] for c, cnt in v.items() if cnt}

    sources = []
    if tip_votes:
        sources.append(("tooltip", votes_to_map(tip_votes), SOURCE_WEIGHT["tooltip"]))
    if orphan_votes:
        sources.append(("tooltip-position", votes_to_map(orphan_votes), 2.6))
    if tip_approx:
        sources.append(("tooltip-approx", votes_to_map(tip_approx), 1.2))
    for name, weight in (("library", 3.0), ("element-data", 3.0), ("runtime", 2.0),
                         ("network", 2.0), ("globals", 2.0)):
        v = votes_to_map(mined_by_source.get(name) or {})
        if len(v) >= 2:
            sources.append((name, v, weight))
    for name, v, weight in (("dom-title", title_votes, 4.0), ("dom-attr", attr_votes, 1.5),
                            ("dom-table", table_votes, 1.0), ("dom-text", text_votes, 0.7)):
        m = votes_to_map(v)
        if len(m) >= 2:
            sources.append((name, m, weight))

    combined: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for _name, values, weight in sources:
        for code, val in values.items():
            combined[code][val] += weight
    combined_map = votes_to_map(combined)

    codes = set(combined_map) | set(votes_to_map(tip_votes))
    codes |= set(expected_codes(codes) or set())
    exp = expected_codes(codes)
    if exp:
        codes = exp

    def complete(values: dict[str, int]) -> bool:
        return bool(exp) and exp.issubset(values.keys())

    candidates = []
    if tip_votes:
        candidates.append({"name": "tooltip", "values": votes_to_map(tip_votes)})
    if combined_map:
        candidates.append({"name": "combined", "values": combined_map})
    if orphan_votes:
        candidates.append({"name": "tooltip-position", "values": votes_to_map(orphan_votes)})
    for name, _w in (("library", 3.0), ("network", 2.0), ("runtime", 2.0)):
        v = votes_to_map(mined_by_source.get(name) or {})
        if len(v) >= 2:
            candidates.append({"name": name, "values": v})
    # dedupe, prefer complete, larger coverage, and earlier (stronger) evidence
    seen = set()
    ordered = []
    for idx, c in enumerate(candidates):
        key = tuple(sorted(c["values"].items()))
        if not c["values"] or key in seen:
            continue
        seen.add(key)
        ordered.append({**c, "coverage": len(c["values"]), "complete": complete(c["values"]), "rank": idx})
    ordered.sort(key=lambda c: (not c["complete"], -c["coverage"], c["rank"]))

    assignments = find_assignments(visible_texts, hidden_texts, [d for _k, d in data_sources])

    return {
        "code_pattern": code_name,
        "codes": sorted(combined_map, key=natural_key),
        "expected_codes": sorted(exp, key=natural_key) if exp else [],
        "assignments": assignments[:8],
        "candidates": ordered,
        "tooltip_votes": {c: dict(v) for c, v in tip_votes.items()},
        "sources": [{"name": n, "weight": w, "count": len(v)} for n, v, w in sources],
        "sweep": cap.get("sweep"),
        "stats": {"logs": len(logs), "frames": len(frames), "network": len(cap.get("network") or []),
                  "blobs": len(blobs)},
    }
