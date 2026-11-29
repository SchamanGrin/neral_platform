// Страница отчёта: блоки документа → листы A4. Своя раскладка (R36): блоки идут по листам, текст и таблица
// переносятся (у таблицы повторяется шапка), заголовок не остаётся последним, ручной разрыв соблюдается.
// Готовность — document.documentElement.dataset.reportReady = "1" (ошибка — "error"). window.__nrLint() отдаёт
// геометрию, контраст и числа для `report lint`.
(function () {
  "use strict";
  const DOC = JSON.parse(document.getElementById("nr-doc").textContent);
  const PKG = JSON.parse(document.getElementById("nr-pkg").textContent);
  window.__nrBlockErrors = [];
  window.__nrViolations = [];
  document.addEventListener("securitypolicyviolation", (e) => {
    window.__nrViolations.push({ uri: e.blockedURI, directive: e.violatedDirective });
  });

  const root = document.querySelector(".nr-report");
  const css = (name) => getComputedStyle(root).getPropertyValue(name).trim();
  const landscape = (DOC.layout.page || {}).orientation === "landscape";

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function mark(e, b) {
    e.dataset.blockId = b.id;
    e.dataset.blockType = b.type.startsWith("custom:") ? "custom" : b.type;
    e.classList.add("nr-block");
    const st = b.style || {};
    if (st.class) String(st.class).split(/\s+/).filter(Boolean).forEach((c) => e.classList.add(c));
    if (b.edited && (PKG.edits === "mark" || PKG.edits === "footnote")) e.dataset.edited = PKG.edits; // F6
    return e;
  }

  function errorPlate(e, b, err) {
    e.textContent = "";
    e.appendChild(el("div", "nr-block-error", "ошибка блока " + b.id + ": " + (err && err.message || err)));
    window.__nrBlockErrors.push({ block: b.id, message: String(err && err.message || err) });
    console.error("[nr-block " + b.id + "] " + (err && err.message || err));
  }

  function fmtValue(v) {
    if (v == null) return "—";
    if (typeof v !== "number") return String(v);
    const neg = v < 0;
    const s = Math.abs(v).toFixed(Number.isInteger(v) ? 0 : 2);
    const [i, f] = s.split(".");
    const g = i.replace(/\B(?=(\d{3})+(?!\d))/g, " ");
    return (neg ? "−" : "") + g + (f ? "," + f : "");
  }

  // --- блоки ------------------------------------------------------------------------------------------------

  function chartSpec(b) {
    const p = b.props || {};
    const accent = css("--nr-color-accent") || "#1f5fbf";
    let spec;
    const rows = (b.data && b.data.facts) || [];
    if (p.spec) {
      spec = JSON.parse(JSON.stringify(PKG.charts[p.spec] || {}));
    } else {
      const x = p.x || "key", y = p.y || "value";
      const xenc = { field: x, type: "nominal", sort: null, axis: { labelAngle: 0, title: null } };
      if (p.preset === "line") {
        spec = { mark: { type: "line", point: true, color: accent }, encoding: { x: xenc, y: { field: y, type: "quantitative", title: null } } };
      } else if (p.preset === "waterfall") {
        let acc = 0;
        const wf = rows.map((r) => { const s = acc; acc += Number(r[y]) || 0; return Object.assign({}, r, { _s: s, _e: acc, _up: (Number(r[y]) || 0) >= 0 }); });
        spec = { data: { values: wf }, mark: "bar", encoding: { x: xenc, y: { field: "_s", type: "quantitative", title: null }, y2: { field: "_e" },
          color: { field: "_up", type: "nominal", legend: null, scale: { domain: [true, false], range: [css("--nr-color-up") || "#1d7a4c", css("--nr-color-down") || "#b3261e"] } } } };
      } else if (p.preset === "stacked") {
        spec = { mark: "bar", encoding: { x: xenc, y: { field: y, type: "quantitative", stack: "normalize", title: null }, color: { field: p.series || "key", type: "nominal" } } };
      } else if (p.preset === "scatter") {
        spec = { mark: { type: "point", color: accent }, encoding: { x: { field: x, type: "quantitative" }, y: { field: y, type: "quantitative" } } };
      } else {
        spec = { mark: { type: "bar", color: accent }, encoding: { x: xenc, y: { field: y, type: "quantitative", title: null } } };
      }
    }
    if (!spec.data) spec.data = { name: "facts" };
    spec.datasets = Object.assign({}, spec.datasets || {}, { facts: rows });
    Object.keys(b.data || {}).forEach((k) => { if (k !== "facts") spec.datasets[k] = b.data[k]; });
    if (spec.width == null) spec.width = p.width || 560;
    if (spec.height == null) spec.height = p.height || 160;
    spec.config = Object.assign({ font: css("--nr-font-body"), view: { stroke: null },
      axis: { labelColor: css("--nr-color-muted"), gridColor: css("--nr-color-line"), domainColor: css("--nr-color-line") } }, spec.config || {});
    spec.background = null;
    return spec;
  }

  async function renderBlock(b) {
    const t = b.type;
    let e;
    if (t === "heading") {
      e = el("h2", null, b.text);
    } else if (t === "text") {
      e = el("div", "nr-text");
      (b.paragraphs || []).forEach((p) => {
        const pe = el("p");
        p.runs.forEach((r) => {
          if (r.fact_id) { const s = el("span", "nr-fact", r.text); s.dataset.factId = r.fact_id; pe.appendChild(s); }
          else pe.appendChild(document.createTextNode(r.text));
        });
        e.appendChild(pe);
      });
    } else if (t === "kpi" || t === "number") {
      e = el("div", t === "kpi" ? "nr-kpi" : "nr-number");
      e.appendChild(el("div", "nr-kpi__label", b.label || ""));
      const v = el("div", "nr-kpi__value", b.text || "—");
      if (b.fact_ids && b.fact_ids[0]) v.dataset.factId = b.fact_ids[0];
      e.appendChild(v);
    } else if (t === "table") {
      e = el("table", "nr-table");
      const thead = el("thead"), hr = el("tr");
      (b.columns || []).forEach((c) => hr.appendChild(el("th", null, c)));
      thead.appendChild(hr);
      e.appendChild(thead);
      const tb = el("tbody");
      const key = b.key || [];
      (b.rows || []).forEach((r) => {
        const tr = el("tr");
        tr.dataset.rowKey = JSON.stringify(r.key || []);
        r.cells.forEach((c) => {
          const td = el("td");
          if (c.fact_id) { td.className = "nr-num"; td.dataset.factId = c.fact_id; td.textContent = c.text != null ? c.text : fmtValue(c.value); }
          else { td.textContent = c.text; if (key.includes(c.col) || c.col === "Показатель") td.classList.add("nr-key"); }
          tr.appendChild(td);
        });
        tb.appendChild(tr);
      });
      e.appendChild(tb);
    } else if (t === "chart") {
      e = el("div", "nr-chart");
      try {
        await vegaEmbed(e, chartSpec(b), { renderer: "svg", actions: false });
      } catch (err) { errorPlate(e, b, err); }
    } else if (t === "methodology") {
      e = el("div", "nr-method");
      e.appendChild(el("p", null, b.text || ""));
    } else if (t === "image") {
      e = el("div", "nr-image");
      const src = PKG.assets[(b.props || {}).src];
      if (src) { const img = el("img"); img.src = src; img.style.maxWidth = "100%"; e.appendChild(img); }
    } else if (t.startsWith("custom:")) {
      e = el("div", "nr-custom");
      const code = PKG.blocks[t.slice(7)];
      try {
        const url = URL.createObjectURL(new Blob([code || ""], { type: "text/javascript" }));
        const mod = await import(url);
        const ctx = { tokens: (n) => css("--nr-" + n), format: (f) => (f && f.text) || fmtValue(f && f.value), mm: (n) => n * 96 / 25.4 };
        await mod.render(e, b.data || {}, ctx);
      } catch (err) { errorPlate(e, b, err); }
    } else {
      e = el("div", "nr-unknown", "");
    }
    return mark(e, b);
  }

  // --- листы ------------------------------------------------------------------------------------------------

  const sheets = [];
  function newSheet() {
    const s = el("section", "nr-sheet" + (landscape ? " nr-landscape" : ""));
    const h = el("div", "nr-sheet__header");
    const d = DOC.data || {};
    h.appendChild(el("span", null, "Данные: версия " + (d.version || "—") + ", сняты " + (d.taken_at || "—") +
      ", согласованность " + (d.guarantee || "—")));
    s.appendChild(h);
    const body = el("div", "nr-sheet__body");
    s.appendChild(body);
    const f = el("div", "nr-sheet__footer");
    f.appendChild(el("span", null, DOC.report.title || ""));
    f.appendChild(el("span", "nr-page-no", ""));
    s.appendChild(f);
    root.appendChild(s);
    sheets.push(s);
    if (sheets.length === 1) body.appendChild(el("h1", "nr-title", DOC.report.title || ""));
    return body;
  }
  const fits = (body) => body.scrollHeight <= body.clientHeight + 0.5;
  const blocksIn = (body) => [...body.children].filter((c) => c.dataset.blockId);

  function splitTail(e) {
    // текст — по абзацам, таблица — по строкам (шапка повторяется): часть-хвост на следующий лист
    const part = String(Number(e.dataset.blockPart || 0) + 1);
    if (e.dataset.blockType === "text" && e.children.length > 1) {
      const tail = e.cloneNode(false); tail.dataset.blockPart = part;
      return { tail, move: () => tail.prepend(e.lastElementChild), can: () => e.children.length > 1,
               size: () => tail.children.length, back: () => { while (tail.firstChild) e.appendChild(tail.firstChild); } };
    }
    if (e.dataset.blockType === "table") {
      const tb = e.querySelector("tbody");
      if (!tb || tb.children.length < 2) return null;
      const tail = e.cloneNode(false); tail.dataset.blockPart = part;
      tail.appendChild(e.querySelector("thead").cloneNode(true));
      const ttb = el("tbody"); tail.appendChild(ttb);
      return { tail, move: () => ttb.prepend(tb.lastElementChild), can: () => tb.children.length > 1,
               size: () => ttb.children.length, back: () => { while (ttb.firstChild) tb.appendChild(ttb.firstChild); } };
    }
    return null;
  }

  function place(e, state) {
    state.body.appendChild(e);
    if (fits(state.body)) return;
    const sp = splitTail(e);
    if (sp) {
      while (!fits(state.body) && sp.can()) sp.move();
      if (fits(state.body) && sp.size() > 0) { state.body = newSheet(); place(sp.tail, state); return; }
      sp.back();
    }
    const others = blocksIn(state.body).filter((c) => c !== e);
    if (others.every((c) => c.dataset.blockType === "heading")) return; // один на листе — переполнение покажет lint
    e.remove();
    const last = blocksIn(state.body).pop();
    const carry = last && last.dataset.blockType === "heading" ? [last] : [];
    carry.forEach((h) => h.remove());
    state.body = newSheet();
    carry.forEach((h) => state.body.appendChild(h));
    place(e, state);
  }

  async function main() {
    await document.fonts.ready;
    const rendered = [];
    for (const b of DOC.blocks) rendered.push(b.type === "page_break" ? { brk: true } : { b, e: await renderBlock(b) });
    const state = { body: newSheet() };
    for (const r of rendered) {
      if (r.brk) { state.body = newSheet(); continue; }
      place(r.e, state);
    }
    sheets.forEach((s, i) => { s.querySelector(".nr-page-no").textContent = "стр. " + (i + 1) + " из " + sheets.length; });
    if (PKG.edits === "footnote") sheets.forEach((s) => {
      if ([...s.querySelectorAll("[data-block-id]")].some((c) => c.dataset.edited)) s.querySelector(".nr-sheet__footer").prepend(el("span", "nr-edits-note", "* правлено вручную"));
    });
    await document.fonts.ready;
    document.documentElement.dataset.reportReady = "1";
  }

  // --- данные для lint --------------------------------------------------------------------------------------

  function lum(c) {
    const m = c.match(/rgba?\(([^)]+)\)/);
    if (!m) return null;
    const p = m[1].split(",").map((x) => parseFloat(x));
    const ch = p.slice(0, 3).map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
    return { l: 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2], a: p.length > 3 ? p[3] : 1 };
  }
  function bgOf(node) {
    for (let n = node; n && n.nodeType === 1; n = n.parentElement) {
      const c = lum(getComputedStyle(n).backgroundColor);
      if (c && c.a > 0.5) return c.l;
    }
    return 1;
  }
  const norm = (s) => s.replace(/[\s  ]/g, "").replace(/[−–]/g, "-").replace(",", ".");

  window.__nrLint = function () {
    const issues = [];
    const add = (rule, block, page, detail, hint) => issues.push({ rule, block, page, detail, hint });
    const allowed = new Set();
    document.querySelectorAll("[data-fact-id]").forEach((e) => (e.textContent.match(/-?\d[\d\s .,]*/g) || []).forEach((n) => allowed.add(norm(n))));
    DOC.blocks.forEach((b) => {
      const fs = (b.data && b.data.facts) ? (Array.isArray(b.data.facts) ? b.data.facts : Object.values(b.data.facts)) : [];
      fs.forEach((f) => { if (typeof f.value === "number") { allowed.add(norm(String(f.value))); allowed.add(norm(fmtValue(f.value))); } if (f.text) (f.text.match(/-?\d[\d\s .,]*/g) || []).forEach((n) => allowed.add(norm(n))); });
    });
    sheets.forEach((s, i) => {
      const body = s.querySelector(".nr-sheet__body");
      const sr = s.getBoundingClientRect(), br = body.getBoundingClientRect();
      const top = blocksIn(body);
      if (!top.length) add("empty_page", null, i + 1, "на листе нет блоков", "уберите лишний разрыв страницы");
      if (top.length && i < sheets.length - 1 && top[top.length - 1].dataset.blockType === "heading")
        add("orphan_heading", top[top.length - 1].dataset.blockId, i + 1, "заголовок последний на листе", "заголовок переносится вместе со следующим блоком");
      top.forEach((e, k) => {
        const r = e.getBoundingClientRect(), id = e.dataset.blockId;
        if (r.left < sr.left - 1 || r.right > sr.right + 1 || r.top < sr.top - 1)
          add("off_page", id, i + 1, "блок за пределами листа", "проверьте ширину и отступы в print.css");
        else if (r.bottom > br.bottom + 1 || r.right > br.right + 1 || r.left < br.left - 1)
          add("overflow", id, i + 1, "блок выходит за поле листа на " + Math.round(Math.max(r.bottom - br.bottom, r.right - br.right, br.left - r.left)) + " px", "уменьшите блок или разбейте его");
        const cs = getComputedStyle(e);
        if (cs.overflow !== "visible" && (e.scrollHeight > e.clientHeight + 1 || e.scrollWidth > e.clientWidth + 1))
          add("clipped", id, i + 1, "содержимое блока обрезано", "уберите фиксированную высоту или overflow");
        for (let j = 0; j < k; j++) {
          const o = top[j].getBoundingClientRect();
          const w = Math.min(r.right, o.right) - Math.max(r.left, o.left), h = Math.min(r.bottom, o.bottom) - Math.max(r.top, o.top);
          if (w > 1 && h > 1) add("overlap", id, i + 1, "блок налезает на " + top[j].dataset.blockId, "проверьте позиционирование в print.css");
        }
      });
    });
    const contrastSeen = new Set();
    document.querySelectorAll("[data-block-id]").forEach((blk) => {
      const id = blk.dataset.blockId;
      const page = sheets.indexOf(blk.closest(".nr-sheet")) + 1;
      const walker = document.createTreeWalker(blk, NodeFilter.SHOW_TEXT);
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        const txt = n.textContent;
        if (!txt.trim()) continue;
        const pe = n.parentElement;
        if (!contrastSeen.has(id)) {
          const fg = lum(getComputedStyle(pe).color);
          if (fg) {
            const bg = bgOf(pe);
            const ratio = (Math.max(fg.l, bg) + 0.05) / (Math.min(fg.l, bg) + 0.05);
            if (ratio < 4.5) { contrastSeen.add(id); add("contrast", id, page, "контраст текста " + ratio.toFixed(2) + " : 1 (нужно ≥ 4,5)", "затемните цвет текста или осветлите фон"); }
          }
        }
        if (pe.closest("[data-fact-id], td.nr-key, .nr-block-error")) continue;
        const svgAncestor = pe.closest("svg");
        if (svgAncestor) {
          const chartBlock = DOC.blocks.find((b) => b.id === id);
          if (!(chartBlock && chartBlock.props && chartBlock.props.spec)) continue;
          if (pe.closest("[class*='role-axis'], [class*='role-legend'], [class*='role-title']")) continue;
        }
        (txt.match(/-?\d[\d\s .,]*\d|\d/g) || []).forEach((num) => {
          if (!allowed.has(norm(num))) issues.push({ rule: "unverified_number", block: id, page, detail: "число " + num.trim() + " не найдено среди фактов", hint: "выводите числа из фактов (ctx.format) или подтвердите предупреждение в methodology.md", severity: "warning" });
        });
      }
    });
    return issues;
  };

  main().catch((err) => { console.error("[nr-layout] " + (err && err.stack || err)); document.documentElement.dataset.reportReady = "error"; });
})();
