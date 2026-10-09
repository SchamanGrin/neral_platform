// <neral-report> — встраиваемый блок отчёта (R20, R21): один ES-модуль, чистый DOM, Shadow DOM, без зависимостей.
//
// Атрибуты: report, mode=button|inline, api, installation, slot=personal|shared.
// Свойства: context, tokenProvider (async () => токен), params (необязательно; без него — default схемы пакета, R6).
// События: neral-report:started | ready | error | refreshed. Части Shadow DOM: run, generate, refresh, status,
// data-label, history, document. Тема — CSS-переменные --neral-report-*.
// Без tokenProvider виджет инсталляции public берёт токен сам (POST /v1/public/token), метку sub хранит в localStorage.

const TAG = "neral-report";

const CSS = `
:host { display: block; font: 14px/1.4 var(--neral-report-font, system-ui, sans-serif);
  color: var(--neral-report-fg, #1d2330); }
:host([hidden]) { display: none; }
button { font: inherit; cursor: pointer; border-radius: 6px; padding: 6px 14px;
  border: 1px solid var(--neral-report-accent, #2f5bd3); background: var(--neral-report-accent, #2f5bd3); color: #fff; }
button.ghost { background: transparent; color: var(--neral-report-accent, #2f5bd3); }
button:disabled { opacity: .6; cursor: progress; }
.bar { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; margin-bottom: 8px; }
.status { color: var(--neral-report-muted, #5b6475); }
.status.err { color: var(--neral-report-error, #b42318); }
.label { color: var(--neral-report-muted, #5b6475); }
.empty { padding: 16px; border: 1px dashed var(--neral-report-border, #c9cfdb); border-radius: 8px;
  background: var(--neral-report-bg, transparent); }
details ul { margin: 6px 0 0; padding-left: 18px; }
details button { padding: 0; border: 0; background: none; color: var(--neral-report-accent, #2f5bd3); }
iframe { display: block; width: 100%; height: var(--neral-report-height, 640px); border: 1px solid
  var(--neral-report-border, #c9cfdb); border-radius: 8px; background: #fff; }
`;

const STATUS = { queued: "В очереди…", running: "Считаю…", succeeded: "Готово", failed: "Ошибка",
                 cancelled: "Отменено" };

function h(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "on") for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
    else if (v != null) e.setAttribute(k, v);
  }
  for (const k of kids) if (k != null) e.append(k);
  return e;
}

function when(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d) ? String(iso) : d.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
}

class NeralReport extends HTMLElement {
  static get observedAttributes() { return ["report", "mode", "slot", "api", "installation"]; }

  constructor() {
    super();
    this._ctx = {};
    this._params = undefined;
    this._tp = null;
    this._pub = null;            // токен public, выданный сервисом: {token, exp}
    this._seq = 0;
    this._busy = false;
    this._timer = 0;
    this.attachShadow({ mode: "open" }).append(h("style", {}, CSS), this._root = h("div", { part: "root" }));
  }

  connectedCallback() { this._schedule(); }
  attributeChangedCallback() { this._schedule(); }

  get context() { return this._ctx; }
  set context(v) { this._ctx = v && typeof v === "object" ? v : {}; this._schedule(); }
  get params() { return this._params; }
  set params(v) { this._params = v && typeof v === "object" ? v : undefined; }
  get tokenProvider() { return this._tp; }
  set tokenProvider(fn) { this._tp = typeof fn === "function" ? fn : null; this._schedule(); }

  get api() { return (this.getAttribute("api") || location.origin).replace(/\/+$/, ""); }
  get mode() { return this.getAttribute("mode") === "button" ? "button" : "inline"; }
  get report() { return this.getAttribute("report") || ""; }
  get slot() { return this.getAttribute("slot") === "shared" ? "shared" : "personal"; }

  /** «Обновить» снаружи (iframe, хост): новый прогон по текущему контексту. */
  refresh() { return this._start("refresh"); }
  run() { return this._start(this.mode === "button" ? "run" : "generate"); }

  // Свойства хост обычно ставит сразу после определения элемента — обновление откладывается до конца задачи.
  _schedule() {
    clearTimeout(this._timer);
    this._timer = setTimeout(() => { if (this.isConnected) this._update(); }, 0);
  }

  _emit(type, detail) {
    this.dispatchEvent(new CustomEvent("neral-report:" + type, { detail, bubbles: true, composed: true }));
  }

  async _token() {
    if (this._tp) return await this._tp();
    if (this._pub && this._pub.exp > Date.now() + 30000) return this._pub.token;
    const inst = this.getAttribute("installation") || "";
    const key = `neral-report:sub:${this.api}|${inst}`;
    let sub = null;
    try { sub = localStorage.getItem(key); } catch (e) { /* хранилище недоступно — новая метка */ }
    const r = await fetch(this.api + "/v1/public/token", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(sub ? { installation: inst, sub } : { installation: inst }) });
    if (!r.ok) throw await this._problem(r);
    const b = await r.json();
    try { localStorage.setItem(key, b.sub); } catch (e) { /* без метки личный слот не переживёт перезагрузку */ }
    this._pub = { token: b.token, exp: b.expires_at ? Date.parse(b.expires_at) : Date.now() + 600000 };
    return b.token;
  }

  async _fetch(path, opts = {}) {
    const token = await this._token();
    const r = await fetch(this.api + path, { ...opts, headers: { ...(opts.headers || {}), Authorization: "Bearer " + token } });
    if (r.status === 401) this._pub = null;
    return r;
  }

  async _problem(r) {
    let b = {};
    try { b = await r.json(); } catch (e) { /* не problem+json */ }
    const err = new Error(b.detail || r.statusText || "ошибка " + r.status);
    err.code = b.code || "http_" + r.status;
    return err;
  }

  _fail(err) {
    const detail = { code: err.code || "error", message: err.message || String(err) };
    this._status("Не получилось: " + detail.message, true);
    this._emit("error", detail);
  }

  _status(text, err = false) {
    const s = this._root.querySelector('[part~="status"]');
    if (s) { s.textContent = text; s.classList.toggle("err", err); }
  }

  async _update() {
    if (this.mode === "button") {
      if (!this._root.querySelector('[part~="run"]')) {
        this._root.replaceChildren(h("div", { class: "bar" },
          h("button", { part: "run", type: "button", on: { click: () => this.run() } }, "Сформировать отчёт"),
          h("span", { part: "status", class: "status", role: "status" })));
      }
      return;
    }
    try { await this._load(); } catch (e) { this._fail(e); }
  }

  async _load(show = null) {
    const seq = ++this._seq;
    const q = new URLSearchParams({ report: this.report, slot: this.slot, context: JSON.stringify(this._ctx) });
    const r = await this._fetch("/v1/slots?" + q);
    if (seq !== this._seq) return;
    if (r.status === 404) { this._renderEmpty(); return; }
    if (!r.ok) throw await this._problem(r);
    const slot = await r.json();
    const pick = show || { document_id: slot.document_id, version: slot.version };
    const html = await this._fetch(`/v1/documents/${encodeURIComponent(pick.document_id)}/versions/${pick.version}/html`);
    if (!html.ok) throw await this._problem(html);
    const text = await html.text();
    if (seq !== this._seq) return;
    this._renderDoc(slot, pick, text);
  }

  _renderEmpty() {
    this._root.replaceChildren(h("div", { class: "empty" },
      h("div", { class: "bar" },
        h("span", {}, "Отчёта для этого контекста ещё нет."),
        h("button", { part: "generate", type: "button", on: { click: () => this.run() } }, "Сформировать"),
        h("span", { part: "status", class: "status", role: "status" }))));
  }

  _renderDoc(slot, pick, html) {
    const d = slot.data || {};
    const label = `Данные: версия ${d.version ?? "—"}, сняты ${when(d.taken_at || slot.created_at)}`;
    const items = (slot.history || []).map((x) => h("li", {},
      h("button", { type: "button", on: { click: () => this._load(x).catch((e) => this._fail(e)) } },
        `${when(x.created_at)} · версия ${x.version}` + (x.document_id === pick.document_id ? " (показан)" : ""))));
    const frame = h("iframe", { part: "document", sandbox: "allow-scripts", title: "Отчёт", referrerpolicy: "no-referrer" });
    frame.srcdoc = html;
    this._root.replaceChildren(
      h("div", { class: "bar" },
        h("span", { part: "data-label", class: "label" }, label),
        h("button", { part: "refresh", type: "button", class: "ghost", on: { click: () => this.refresh() } }, "Обновить"),
        h("span", { part: "status", class: "status", role: "status" })),
      h("details", { part: "history" }, h("summary", {}, `Прежние документы (${items.length})`), h("ul", {}, ...items)),
      frame);
  }

  async _start(kind) {
    if (this._busy) return;
    this._busy = true;
    // Вкладку открываем синхронно в обработчике нажатия — иначе её заблокирует браузер; адрес ставим по готовности.
    let win = null;
    if (kind === "run") {
      win = window.open("", "_blank");
      if (win) try { win.opener = null; } catch (e) { /* уже чужой контекст */ }
    }
    for (const b of this._root.querySelectorAll("button")) b.disabled = true;
    this._status("Запуск…");
    this._emit("started", { report: this.report, context: this._ctx });
    try {
      const body = { report: this.report, context: this._ctx, slot: this.slot };
      if (this._params) body.params = this._params;
      const r = await this._fetch("/v1/runs", { method: "POST", headers: { "Content-Type": "application/json" },
                                                body: JSON.stringify(body) });
      if (r.status !== 202) throw await this._problem(r);
      const run = await r.json();
      const done = await this._follow(run.run_id);
      if (kind === "run") {
        const c = await this._fetch("/v1/codes", { method: "POST", headers: { "Content-Type": "application/json" },
                                                   body: JSON.stringify({ kind: "session" }) });
        if (!c.ok) throw await this._problem(c);
        const { code } = await c.json();
        const url = `${this.api}/documents/${encodeURIComponent(done.document_id)}?code=${encodeURIComponent(code)}`;
        if (win) win.location.href = url;
        else this._root.querySelector('[part~="status"]')?.replaceChildren(
          h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, "Открыть отчёт"));
        if (win) this._status("Готово — отчёт открыт в новой вкладке");
        this._emit("ready", done);
      } else {
        await this._load();
        this._emit(kind === "refresh" ? "refreshed" : "ready", done);
      }
    } catch (e) {
      if (win) win.close();
      this._fail(e);
    } finally {
      this._busy = false;
      for (const b of this._root.querySelectorAll("button")) b.disabled = false;
    }
  }

  /** События прогона (SSE через fetch: нужен заголовок Authorization) до done или error. */
  async _follow(runId) {
    let last = null;
    for (let attempt = 0; attempt < 20; attempt++) {
      const headers = { Accept: "text/event-stream" };
      if (last) headers["Last-Event-ID"] = last;
      const r = await this._fetch(`/v1/runs/${encodeURIComponent(runId)}/events`, { headers });
      if (!r.ok) throw await this._problem(r);
      const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += value.replace(/\r\n/g, "\n");
        let i;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const ev = {};
          for (const line of buf.slice(0, i).split("\n")) {
            const k = line.indexOf(":");
            if (k <= 0) continue;
            const f = line.slice(0, k), v = line.slice(k + 1).replace(/^ /, "");
            ev[f] = f in ev ? ev[f] + "\n" + v : v;
          }
          buf = buf.slice(i + 2);
          if (ev.id) last = ev.id;
          const data = ev.data ? JSON.parse(ev.data) : {};
          if (ev.event === "step") this._status(`Шаг ${data.n}${data.total ? " из " + data.total : ""}: ${data.name}`);
          else if (ev.event === "status") {
            this._status(STATUS[data.status] || data.status);
            if (data.status === "cancelled") throw Object.assign(new Error("прогон отменён"), { code: "cancelled" });
          } else if (ev.event === "done") return data;
          else if (ev.event === "error") throw Object.assign(new Error(data.message || "прогон не удался"),
                                                             { code: data.code });
        }
      }
      const s = await this._fetch(`/v1/runs/${encodeURIComponent(runId)}`);         // поток оборвался — статус
      if (!s.ok) throw await this._problem(s);
      const st = await s.json();
      if (st.status === "succeeded") return { document_id: st.document_id, version: st.version };
      if (st.status === "failed" || st.status === "cancelled") {
        throw Object.assign(new Error(st.error?.message || STATUS[st.status]), { code: st.error?.code || st.status });
      }
    }
    throw Object.assign(new Error("нет событий прогона"), { code: "unavailable" });
  }
}

if (!customElements.get(TAG)) customElements.define(TAG, NeralReport);
