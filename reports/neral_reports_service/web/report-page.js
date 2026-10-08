// Страница отчёта сервиса (R25–R29): обвязка вокруг листов механизма — версии, журнал правок, правка, печать.
// Листы раскладывает page.js механизма; правка — поля на месте блоков (contenteditable), сохранение — PUT
// /v1/documents/{id}/versions, листы после сохранения раскладывает заново сервер (перезагрузка страницы).
// Токен сеанса читается из страницы и сразу убирается из DOM — до кода своих блоков пакета.
(function () {
  "use strict";
  const cfgEl = document.getElementById("nrs-page");
  const CFG = JSON.parse(cfgEl.textContent);
  const TOKEN = CFG.token;
  cfgEl.remove();
  const DOC = JSON.parse(document.getElementById("nr-doc").textContent);
  const byId = Object.fromEntries(DOC.blocks.map((b) => [b.id, b]));
  const $ = (sel, root) => (root || document).querySelector(sel);

  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v == null || v === false) return;
      if (k === "class") e.className = v; else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v === true ? "" : v);
    });
    kids.flat().forEach((k) => k != null && e.append(k));
    return e;
  }
  const when = (iso) => { try { return new Date(iso).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" }); } catch (e) { return iso; } };
  const STATUS = { generated: "сформирована", edited: "правка" };
  const short = (v) => {
    const s = v == null ? "—" : typeof v === "string" ? v : Array.isArray(v) ? v.map((c) => c.col + ": " + (c.text ?? "—")).join("; ")
      : (v.text ?? JSON.stringify(v));
    return s.length > 160 ? s.slice(0, 157) + "…" : s;
  };

  // --- печать (R29): листы один в один — Chromium; Firefox и Safari — подсказка ----------------------------------

  const ua = navigator.userAgent;
  const chromium = /(Chrome|Chromium|HeadlessChrome|CriOS|Edg)\//.test(ua) && !/Firefox\//.test(ua);
  const hint = el("div", { class: "nrs-hint", "data-part": "print-hint", role: "alert", hidden: true },
    el("p", null, "Листы печатаются один в один в браузерах на Chromium (Chrome, Edge, Яндекс Браузер). " +
      "Здесь вёрстка печати может сместиться."),
    el("div", { class: "nrs-row" },
      el("button", { type: "button", onclick: () => window.print() }, "Всё равно печатать"),
      el("button", { type: "button", class: "nrs-quiet", onclick: () => { hint.hidden = true; } }, "Закрыть")));
  function print() {
    if (chromium) window.print();
    else hint.hidden = false;
  }

  // --- правка (R26) -------------------------------------------------------------------------------------------

  const status = el("span", { class: "nrs-status", "data-part": "status", "aria-live": "polite" });
  const saveBtn = el("button", { type: "button", class: "nrs-primary", "data-part": "save", disabled: true, hidden: !CFG.can_edit,
    onclick: save }, "Сохранить");
  const undoBtn = el("button", { type: "button", class: "nrs-quiet", disabled: true, hidden: !CFG.can_edit,
    onclick: () => location.reload() }, "Отменить правки");
  let dirty = false;
  function setStatus(text, kind) { status.textContent = text || ""; status.dataset.kind = kind || ""; }
  function markDirty() {
    if (dirty) return;
    dirty = true; saveBtn.disabled = false; undoBtn.disabled = false;
    setStatus("Есть несохранённые правки");
  }
  window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });

  function editable(node, single) {
    node.setAttribute("contenteditable", "true");
    node.setAttribute("spellcheck", "true");
    node.classList.add("nrs-editable");
    node.addEventListener("input", markDirty);
    node.addEventListener("paste", (e) => {
      e.preventDefault();
      document.execCommand("insertText", false, (e.clipboardData || window.clipboardData).getData("text/plain"));
    });
    if (single) node.addEventListener("keydown", (e) => { if (e.key === "Enter") e.preventDefault(); });
  }
  function enableEditing() {
    document.querySelectorAll(".nr-sheet [data-block-id]").forEach((e) => {
      const t = e.dataset.blockType;
      if (t === "text") editable(e, false);
      else if (t === "heading") editable(e, true);
      else if (t === "kpi" || t === "number") { const v = $(".nr-kpi__value", e); if (v) editable(v, true); }
      else if (t === "table") e.querySelectorAll("tbody td").forEach((td) => editable(td, true));
      else if (t === "methodology") e.querySelectorAll("p").forEach((p) => editable(p, false));
    });
  }

  const parts = (id) => [...document.querySelectorAll(".nr-sheet [data-block-id]")].filter((e) => e.dataset.blockId === id);
  const clean = (s) => s;   // текст как есть: неразрывные пробелы форматирования чисел — часть текста факта
  function parseNum(text) {   // число из поля: пробелы разрядов и единицы («12 345 ₽», «−3,5 %») отбрасываются
    const m = text.replace(/[\s  ]/g, "").match(/^[^\d\-−–]*([\-−–]?\d+(?:[.,]\d+)?)[^\d]*$/);
    return m ? Number(m[1].replace(/[−–]/, "-").replace(",", ".")) : null;
  }
  function paragraphsOf(nodes) {
    const out = [];
    const push = (runs) => {
      const merged = [];
      runs.forEach((r) => {
        const last = merged[merged.length - 1];
        if (!r.fact_id && last && !last.fact_id) last.text += r.text; else merged.push(r);
      });
      const kept = merged.filter((r) => r.text !== "");
      if (kept.length && kept.some((r) => r.text.trim())) out.push({ runs: kept });
    };
    const runsOf = (node) => {
      const runs = [];
      node.childNodes.forEach((n) => {
        if (n.nodeType === 3) runs.push({ text: clean(n.textContent) });
        else if (n.nodeType === 1 && n.dataset.factId) runs.push({ fact_id: n.dataset.factId, text: clean(n.textContent) });
        else if (n.nodeType === 1 && n.tagName === "BR") runs.push({ text: " " });
        else if (n.nodeType === 1) runsOf(n).forEach((r) => runs.push(r));
      });
      return runs;
    };
    nodes.forEach((blockEl) => blockEl.childNodes.forEach((n) => {
      if (n.nodeType === 1 && (n.tagName === "P" || n.tagName === "DIV")) push(runsOf(n));
      else if (n.nodeType === 3 && n.textContent.trim()) push([{ text: clean(n.textContent) }]);
    }));
    return out;
  }
  function collect() {
    const doc = JSON.parse(JSON.stringify(DOC));
    doc.blocks.forEach((b) => {
      const els = parts(b.id);
      if (!els.length) return;
      if (b.type === "text") b.paragraphs = paragraphsOf(els);
      else if (b.type === "heading") b.text = clean(els[0].textContent).trim();
      else if (b.type === "kpi" || b.type === "number") {
        const v = $(".nr-kpi__value", els[0]);
        const text = clean(v.textContent).trim();
        if (text !== (b.text || "—")) { b.text = text; const n = parseNum(text); b.value = n != null ? n : text; }
      } else if (b.type === "table") {
        const trs = els.flatMap((e) => [...e.querySelectorAll("tbody tr")]);
        (b.rows || []).forEach((r, i) => {
          const tds = trs[i] ? [...trs[i].children] : [];
          r.cells.forEach((c, j) => {
            if (!tds[j]) return;
            const shown = c.fact_id ? (c.text != null ? c.text : String(c.value)) : c.text;
            const text = clean(tds[j].textContent).trim();
            if (text === (shown || "").trim()) return;
            c.text = text;
            if ("value" in c || c.fact_id) { const n = parseNum(text); c.value = n != null ? n : text; }
          });
        });
      } else if (b.type === "methodology") b.text = els.flatMap((e) => [...e.querySelectorAll("p")]).map((p) => clean(p.textContent)).join("\n").trim();
    });
    return doc;
  }

  async function save() {
    saveBtn.disabled = true;
    document.querySelectorAll(".nrs-bad").forEach((e) => e.classList.remove("nrs-bad"));
    setStatus("Сохраняем и проверяем листы…");
    let r, body = {};
    try {
      r = await fetch(`/v1/documents/${encodeURIComponent(CFG.document_id)}/versions`, {
        method: "PUT", headers: { "Content-Type": "application/json", Authorization: "Bearer " + TOKEN },
        body: JSON.stringify({ base_version: CFG.version, document: collect() }) });
      body = await r.json().catch(() => ({}));
    } catch (e) {
      setStatus("Нет связи с сервисом — правки не сохранены", "error"); saveBtn.disabled = false; return;
    }
    if (r.status === 201) { dirty = false; setStatus("Сохранено: версия " + body.version, "ok"); location.replace(location.pathname); return; }
    saveBtn.disabled = false;
    if (r.status === 409) setStatus("Документ уже изменили: откройте последнюю версию и повторите правку", "error");
    else if (body.code === "layout_overflow") {
      (body.blocks || [{ block: body.block_id }]).forEach((i) => parts(i.block).forEach((e) => e.classList.add("nrs-bad")));
      setStatus("Правка не помещается в лист — сократите выделенный блок", "error");
    } else if (r.status === 401) setStatus("Сеанс истёк — откройте отчёт заново из дашборда", "error");
    else setStatus(body.detail || "Не удалось сохранить (" + r.status + ")", "error");
  }

  // --- панель: версии и журнал правок (R25, R27) ---------------------------------------------------------------

  const versions = el("ol", { class: "nrs-versions", "data-part": "versions", reversed: true },
    CFG.versions.slice().reverse().map((v) => el("li", { "aria-current": v.version === CFG.version ? "page" : null },
      el("a", { href: v.version === CFG.latest ? location.pathname : "?v=" + v.version }, "Версия " + v.version),
      el("span", { class: "nrs-meta" }, " · " + (STATUS[v.status] || v.status) + " · " + when(v.created_at) +
        (v.author ? " · " + v.author : "")))));
  const edits = el("div", { class: "nrs-edits", "data-part": "edits" },
    CFG.edits.length ? CFG.edits.slice().reverse().map((e) => el("section", null,
      el("h4", null, "Версия " + e.version + " · " + (e.author || "—") + " · " + when(e.at)),
      el("ul", null, e.changes.map((c) => el("li", null,
        el("code", null, c.block_id), " ",
        el("span", { class: "nrs-before" }, short(c.before)), " → ", el("span", { class: "nrs-after" }, short(c.after)),
        c.fact_link_broken ? el("span", { class: "nrs-badge" }, "связь с фактом разорвана") : null)))))
      : el("p", { class: "nrs-meta" }, "Правок не было."));
  const side = el("aside", { class: "nrs-side", "aria-label": "Версии и журнал правок" },
    el("h3", null, "Версии"), versions, el("h3", null, "Журнал правок"), edits);
  const toggle = el("button", { type: "button", class: "nrs-quiet", "aria-expanded": "false",
    onclick: () => { const open = document.body.classList.toggle("nrs-open"); toggle.setAttribute("aria-expanded", String(open)); } },
    "Версии и правки");
  const label = "Версия " + CFG.version + " · " + (STATUS[CFG.status] || CFG.status) +
    (CFG.version !== CFG.latest ? " (последняя — " + CFG.latest + ")" : "");
  const bar = el("header", { class: "nrs-bar" },
    el("strong", { class: "nrs-title" }, DOC.report.title || "Отчёт"), el("span", { class: "nrs-meta" }, label), status,
    el("span", { class: "nrs-grow" }), undoBtn, saveBtn,
    el("button", { type: "button", "data-part": "print", onclick: print }, "Печать"), toggle);
  document.body.prepend(el("div", { class: "nrs-top" }, bar, hint));   // подсказка — под панелью, в её слое
  document.body.append(side);
  if (window.matchMedia("(min-width: 1400px)").matches) { document.body.classList.add("nrs-open"); toggle.setAttribute("aria-expanded", "true"); }

  // поля правки — сразу по готовности листов, до того как страница объявит готовность наружу
  if (CFG.can_edit) {
    const ready = () => document.documentElement.dataset.reportReady === "1";
    if (ready()) enableEditing();
    else new MutationObserver((_, obs) => { if (ready()) { obs.disconnect(); enableEditing(); } })
      .observe(document.documentElement, { attributes: true, attributeFilter: ["data-report-ready"] });
  }
})();
