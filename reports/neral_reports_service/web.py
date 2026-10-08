"""Страницы сервиса и встраивание (R19–R24): виджет, iframe, ссылка, страница отчёта; CORS по `origins`.

Код доступа приходит в адресе страницы и обменивается на сервере при её выдаче (атомарно, как `POST
/v1/codes:exchange`); первым скриптом страница убирает код из адреса (`history.replaceState`), ответы — с
`Referrer-Policy: no-referrer`. `Origin` — только для CORS и `frame-ancestors`, не удостоверение.
"""

import html
import json
import time
from pathlib import Path

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from . import access, artifacts, auth, config, db

WEB = Path(__file__).resolve().parent / "web"
STRIP_CODE = ("<script>(function(){var u=new URL(location.href);if(u.searchParams.has('code')){"
              "u.searchParams.delete('code');history.replaceState(null,'',u.pathname+u.search+u.hash);}})();</script>")
PAGE_HEADERS = {"Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}


def all_origins() -> list[str]:
    out: list[str] = []
    for inst in config.installations():
        out += [o for o in inst.origins or [] if o not in out]
    return out


def origin_allowed(origin: str) -> bool:
    return any(origin in (inst.origins or []) for inst in config.installations())


def _json_script(el_id: str, data) -> str:
    text = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return f'<script type="application/json" id="{el_id}">{text}</script>'


def _error_page(status: int, text: str, extra_headers: dict | None = None) -> HTMLResponse:
    body = ('<!doctype html><html lang="ru"><head><meta charset="utf-8">' + STRIP_CODE +
            f"<title>Отчёт недоступен</title></head><body><p>{html.escape(text)}</p>"
            "<script>document.documentElement.dataset.reportReady='error';</script></body></html>")
    return HTMLResponse(body, status_code=status, headers={**PAGE_HEADERS, **(extra_headers or {})})


# --- виджет ---------------------------------------------------------------------------------------------------

async def widget(request: Request):
    text = (WEB / "neral-report.js").read_text(encoding="utf-8")
    return Response(text, media_type="text/javascript; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})


# --- ссылка и страница отчёта ---------------------------------------------------------------------------------

SESSION_COOKIE = "nr_doc_session"
# CSP листов механизма + запросы страницы к API своего адреса (сохранение правки)
PAGE_CSP = ("default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' blob:; style-src 'unsafe-inline'; "
            "font-src data:; img-src data: blob:; connect-src 'self'; base-uri 'none'; form-action 'none'")


def _session(doc_id: str, code: str | None, cookie: str | None, kinds: tuple[str, ...]):
    """Код из адреса (обмен на сервере) или токен сеанса из cookie страницы → (principal, токен) или (None, текст)."""
    token = None
    if code:
        try:
            res = access.exchange(code)
        except access.CodeUsed:
            return None, "Ссылка уже использована — откройте отчёт заново из дашборда."
        token = res["token"] if res else None
    elif cookie:
        token = cookie
    else:
        return None, "Нужна ссылка с кодом доступа."
    p = access.verify_token(token) if token else None
    if p is None or p.kind not in kinds or (p.document_id and p.document_id != doc_id):
        return None, ("Ссылка недействительна или отозвана." if code else
                      "Сеанс истёк — откройте отчёт заново из дашборда.")
    return p, token


def _page_data(p: auth.Principal, doc_id: str, want: str | None):
    """Версия к показу, список версий и журнал правок; None — документа или версии нет."""
    from .api import Problem, _load_doc, _ts
    with db.pool().conn() as c:
        try:
            _load_doc(p, doc_id, c)
        except Problem:
            return None
        vs = db.all_(c, "SELECT version, status, author, created_at FROM reports.document_version "
                        "WHERE document_id = %s ORDER BY version", doc_id)
        if not vs:
            return None
        n = vs[-1]["version"]
        if want is not None:
            try:
                n = int(want)
            except ValueError:
                return None
        v = db.one(c, "SELECT document, package_version_id, status FROM reports.document_version "
                      "WHERE document_id = %s AND version = %s", doc_id, n)
        ed = db.all_(c, "SELECT version, author, changes, created_at FROM reports.document_edit "
                        "WHERE document_id = %s ORDER BY version", doc_id)
    if v is None:
        return None
    meta = {"document_id": doc_id, "version": n, "latest": vs[-1]["version"], "status": v["status"],
            "versions": [{"version": r["version"], "status": r["status"], "author": r["author"],
                          "created_at": _ts(r["created_at"])} for r in vs],
            "edits": [{"version": r["version"], "author": r["author"], "at": _ts(r["created_at"]),
                       "changes": r["changes"]} for r in ed]}
    return v, meta


def _render_link(doc_id: str, code: str | None) -> tuple[int, str]:
    """`/r/{id}` — листы одного документа только на чтение (R23)."""
    from neral_reports.render import build_html
    p, token = _session(doc_id, code, None, ("link",))
    if p is None:
        return 401, token
    got = _page_data(p, doc_id, None)
    if got is None:
        return 404, "Документа нет."
    page = build_html(got[0]["document"], artifacts.extract(got[0]["package_version_id"]))
    return 200, page.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + STRIP_CODE, 1)


def _render_page(doc_id: str, code: str | None, cookie: str | None, want: str | None):
    """`/documents/{id}` — листы, версии, журнал правок, правка у `editor`, печать (R25–R29)."""
    from neral_reports.render import build_html
    p, token = _session(doc_id, code, cookie, ("session", "link"))
    if p is None:
        return 401, token, None
    got = _page_data(p, doc_id, want)
    if got is None:
        return 404, "Документа или версии нет.", None
    v, meta = got
    meta.update(token=token, can_edit=p.has("editor") and p.kind == "session" and meta["version"] == meta["latest"])
    extra = "\n".join([_json_script("nrs-page", meta),
                       "<style>", (WEB / "report-page.css").read_text(encoding="utf-8"), "</style>",
                       "<script>", (WEB / "report-page.js").read_text(encoding="utf-8"), "</script>"])
    page = build_html(v["document"], artifacts.extract(v["package_version_id"]), csp=PAGE_CSP, extra=extra)
    page = page.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + STRIP_CODE, 1)
    return 200, page, (token, p.exp)


def _page_headers() -> dict:
    return {**PAGE_HEADERS, "Content-Security-Policy": "frame-ancestors 'none'"}


async def link_page(request: Request):
    """`/r/{id}?code=` — ссылка на чтение одного документа (R23)."""
    status, body = await anyio.to_thread.run_sync(_render_link, request.path_params["doc_id"],
                                                  request.query_params.get("code"))
    if status != 200:
        return _error_page(status, body, _page_headers())
    return HTMLResponse(body, headers=_page_headers())


async def document_page(request: Request):
    """`/documents/{id}?code=` — страница отчёта (R25). Код меняется на токен сеанса; токен кладётся в cookie на
    путь страницы (`HttpOnly`, `SameSite=Lax`) — перезагрузка вкладки и переход по версиям работают без нового кода."""
    doc_id = request.path_params["doc_id"]
    q = request.query_params
    status, body, sess = await anyio.to_thread.run_sync(_render_page, doc_id, q.get("code"),
                                                        request.cookies.get(SESSION_COOKIE), q.get("v"))
    if status != 200:
        resp = _error_page(status, body, _page_headers())
        if status == 401 and not q.get("code"):
            resp.delete_cookie(SESSION_COOKIE, path=f"/documents/{doc_id}")
        return resp
    resp = HTMLResponse(body, headers=_page_headers())
    if q.get("code"):
        token, exp = sess
        resp.set_cookie(SESSION_COOKIE, token, max_age=max(int((exp or 0) - time.time()), 0),
                        path=f"/documents/{doc_id}", httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return resp


# --- iframe ---------------------------------------------------------------------------------------------------

EMBED = """<!doctype html><html lang="ru"><head><meta charset="utf-8">{strip}
<meta name="referrer" content="no-referrer"><title>Отчёт</title>
<style>html,body{{margin:0;background:transparent}}body{{padding:8px}}</style></head><body>
{cfg}
<neral-report id="w"></neral-report>
<script type="module">
import "/widget/neral-report.js";
const cfg = JSON.parse(document.getElementById("nr-embed").textContent);
const anc = location.ancestorOrigins && location.ancestorOrigins.length ? location.ancestorOrigins[0] : null;
const parentOrigin = anc && cfg.origins.includes(anc) ? anc : (cfg.origins.length === 1 ? cfg.origins[0] : null);
const post = (type, payload) => {{
  if (parentOrigin && window.parent !== window) window.parent.postMessage({{type, payload}}, parentOrigin);
}};
let token = cfg.token;
const w = document.getElementById("w");
for (const k of ["report", "mode", "slot", "installation"]) if (cfg[k]) w.setAttribute(k, cfg[k]);
w.setAttribute("api", location.origin);
w.tokenProvider = async () => {{
  if (!token) throw Object.assign(new Error("нет токена сеанса"), {{code: "unauthenticated"}});
  return token;
}};
w.addEventListener("neral-report:error", (e) => post("error", e.detail));
w.addEventListener("neral-report:refreshed", (e) => post("refreshed", e.detail));
window.addEventListener("message", (e) => {{
  if (e.source !== window.parent || !cfg.origins.includes(e.origin)) return;
  const {{type, payload}} = e.data || {{}};
  if (type === "context") {{
    const {{params, ...context}} = payload || {{}};
    if (params) w.params = params;
    w.context = context;
  }} else if (type === "refresh") w.refresh();
  else if (type === "token" && payload && typeof payload.token === "string") token = payload.token;
}});
await customElements.whenDefined("neral-report");
w.context = {{}};
if (cfg.error) post("error", {{code: cfg.error, message: "код доступа недействителен"}});
post("ready", {{report: cfg.report}});
document.documentElement.dataset.reportReady = "1";
</script></body></html>"""


def _embed_session(code: str | None) -> tuple[auth.Principal | None, str | None, str | None]:
    if not code:
        return None, None, None
    try:
        res = access.exchange(code)
    except access.CodeUsed:
        return None, None, "code_used"
    p = access.verify_token(res["token"]) if res else None
    if p is None or p.kind != "session":
        return None, None, "unauthenticated"
    return p, res["token"], None


async def embed_page(request: Request):
    """`/embed/{report}?mode=…&code=…` — iframe с протоколом postMessage (R22)."""
    q = request.query_params
    p, token, err = await anyio.to_thread.run_sync(_embed_session, q.get("code"))
    inst = config.installation(p.installation) if p else None
    origins = list(inst.origins or []) if inst else await anyio.to_thread.run_sync(all_origins)
    cfg = {"report": request.path_params["report"], "mode": "button" if q.get("mode") == "button" else "inline",
           "slot": "shared" if q.get("slot") == "shared" else "personal",
           "installation": p.installation if p else None, "token": token, "origins": origins, "error": err}
    ancestors = " ".join(o for o in origins if o and o != "*") or "'none'"
    headers = {**PAGE_HEADERS, "Content-Security-Policy": f"frame-ancestors {ancestors}; base-uri 'none'; "
                                                          "object-src 'none'"}
    return HTMLResponse(EMBED.format(strip=STRIP_CODE, cfg=_json_script("nr-embed", cfg)), headers=headers)


# --- CORS -----------------------------------------------------------------------------------------------------

class Cors:
    """CORS только для `origins` инсталляций (R24); модуль виджета — для всех (публичный файл без учётных данных)."""

    METHODS = "GET, POST, PUT, DELETE, OPTIONS"
    HEADERS = "authorization, content-type, last-event-id"

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        hdrs = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        origin = hdrs.get("origin")
        allow = None
        if scope["path"].startswith("/widget/"):
            allow = "*"
        elif origin:
            try:
                allow = origin if await anyio.to_thread.run_sync(origin_allowed, origin) else None
            except config.ConfigError:
                allow = None
        if scope["method"] == "OPTIONS" and origin and "access-control-request-method" in hdrs:
            h = {"Vary": "Origin"}
            if allow:
                h.update({"Access-Control-Allow-Origin": allow, "Access-Control-Allow-Methods": self.METHODS,
                          "Access-Control-Allow-Headers": self.HEADERS, "Access-Control-Max-Age": "600"})
            return await Response(status_code=204 if allow else 403, headers=h)(scope, receive, send)

        async def send_cors(msg):
            if msg["type"] == "http.response.start" and origin:
                extra = [(b"vary", b"Origin")]
                if allow:
                    extra.append((b"access-control-allow-origin", allow.encode("latin-1")))
                msg = {**msg, "headers": list(msg.get("headers", [])) + extra}
            await send(msg)

        await self.app(scope, receive, send_cors)
