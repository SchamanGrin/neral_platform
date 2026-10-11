"""Страницы автора (author-workspace R4, R14, R15): поставка CLI и скилла, страница черновика по одноразовому коду.

Страница черновика открывается только кодом `report open` (`POST /v1/codes {kind: author}`): код меняется на сеанс в
cookie на путь отчёта (`HttpOnly`, `SameSite=Strict`, `Secure` на https, ≤ 8 ч) и убирается из адреса переадресацией
до загрузки ресурсов. Сеанс привязан к инсталляции, автору, ключу и отчёту; на каждом запросе ключ перепроверяется по
конфигу — отозванный или истёкший ключ: `404` и удаление сеанса.
"""

import html
import time
from urllib.parse import quote

import anyio
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from . import access, artifacts, auth, config, db, delivery
from .api import Problem
from .author import base_url, load_draft, need_report
from .web import PAGE_HEADERS, STRIP_CODE, _error_page

COOKIE = "nr_author_session"
AUTHOR_HEADERS = {**PAGE_HEADERS, "X-Robots-Tag": "noindex, nofollow", "Content-Security-Policy":
                  "frame-ancestors 'none'"}


# --- поставка (R4) --------------------------------------------------------------------------------------------

DELIVERY = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Neral reports — CLI автора</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:860px;margin:32px auto;padding:0 16px;color:#1d2433}}
code,pre{{font:13px/1.45 ui-monospace,monospace;background:#f3f5f8;border-radius:4px}}code{{padding:1px 4px}}
pre{{padding:10px 12px;overflow-x:auto}}h2{{margin-top:28px}}td{{padding:2px 12px 2px 0;vertical-align:top}}</style>
</head><body>
<h1>CLI автора AI-отчётов</h1>
<p>Колесо <code>report</code> с комплектом знаний агента: рабочее пространство, черновик в сервисе, публикация.
Нужен Python 3.10+; зависимости (PyYAML, jsonschema) ставятся из PyPI.</p>
<table>
<tr><td>Колесо</td><td><a href="{wheel_url}">{wheel}</a><br><small>SHA-256 <code>{wheel_sha}</code></small></td></tr>
<tr><td>Скилл</td><td><a href="{skill_url}">skill.tar.gz</a> (create-ai-report)<br>
<small>SHA-256 <code>{skill_sha}</code></small></td></tr>
</table>
<h2>Установка</h2>
<p>Ubuntu и macOS — <a href="https://docs.astral.sh/uv/">uv</a> или pipx:</p>
<pre>uv tool install {wheel_url}
# или
pipx install {wheel_url}</pre>
<p>Без uv и pipx — своё виртуальное окружение (системный Python закрыт для pip, PEP 668):</p>
<pre>python3 -m venv ~/.venvs/neral-report
~/.venvs/neral-report/bin/pip install {wheel_url}
export PATH="$HOME/.venvs/neral-report/bin:$PATH"</pre>
<p>Windows (PowerShell):</p>
<pre>uv tool install {wheel_url}
# или
py -m venv $env:USERPROFILE\\.venvs\\neral-report
& $env:USERPROFILE\\.venvs\\neral-report\\Scripts\\pip install {wheel_url}</pre>
<h2>Начало работы</h2>
<pre>report init my-report --api {base} --installation &lt;инсталляция&gt;
cd my-report
report login --api {base} --installation &lt;инсталляция&gt;   # ключ автора — из stdin
report sources</pre>
<p>Дальше агент ведёт работу по <code>AGENTS.md</code> и скиллу <code>create-ai-report</code> рабочего
пространства. Ключ автора выдаёт администратор инсталляции; в рабочем пространстве его нет.</p>
</body></html>"""


async def delivery_page(request: Request):
    base = base_url(request)
    whl, skill = await anyio.to_thread.run_sync(delivery.wheel), await anyio.to_thread.run_sync(delivery.skill_tar)
    page = DELIVERY.format(base=html.escape(base), wheel=delivery.wheel_name(),
                           wheel_url=html.escape(f"{base}/author/{delivery.wheel_name()}"),
                           skill_url=html.escape(f"{base}/author/skill.tar.gz"), wheel_sha=delivery.sha256(whl),
                           skill_sha=delivery.sha256(skill))
    return HTMLResponse(page, headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


async def wheel_file(request: Request):
    if request.path_params["name"] + ".whl" != delivery.wheel_name():
        return Response("нет такого файла", status_code=404, media_type="text/plain; charset=utf-8")
    data = await anyio.to_thread.run_sync(delivery.wheel)
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{delivery.wheel_name()}"',
                             "Cache-Control": "no-cache"})


async def skill_file(request: Request):
    data = await anyio.to_thread.run_sync(delivery.skill_tar)
    return Response(data, media_type="application/gzip",
                    headers={"Content-Disposition": 'attachment; filename="skill.tar.gz"', "Cache-Control": "no-cache"})


# --- код страницы черновика (R15) -----------------------------------------------------------------------------

def create_author_code(p: auth.Principal, report: str) -> dict:
    """Одноразовый код страницы черновика: сеанс — на этот отчёт, автора и ключ, не дольше срока ключа."""
    need_report(p, report)
    sub = f"author:{p.author['name']}:{p.author['key_id']}"
    code = access.create_code(auth.Principal(p.installation, sub, [], dict(p.scope), [report], "author", p.exp),
                              "author", None)
    return code


# --- страница черновика (R14) ---------------------------------------------------------------------------------

def _session_principal(token: str, inst_id: str, report: str) -> auth.Principal | None:
    """Сеанс страницы → личность ключа по текущему конфигу; ключ отозван или истёк — сеанс удаляется."""
    s = access.verify_token(token)
    if s is None or s.kind != "author" or s.installation != inst_id or s.reports != [report]:
        return None
    _, name, key_id = (s.sub.split(":", 2) + ["", ""])[:3]
    inst = config.installation(inst_id)
    p = auth.author_principal(inst, name, key_id) if inst else None
    if p is None or not p.may_report(report):
        with db.pool().conn() as c:
            db.run(c, "DELETE FROM reports.session_token WHERE token_hash = %s", access._hash(token))
        return None
    return p


def _pick_draft(c, p: auth.Principal, report: str, n: str | None, draft_id: str | None) -> dict | None:
    if draft_id is None:
        q = ("SELECT id FROM reports.author_draft WHERE installation = %s AND report_id = %s AND author = %s "
             "AND deleted_at IS NULL")
        args = [p.installation, report, p.author["name"]]
        if n is not None:
            try:
                args.append(int(n))
            except ValueError:
                return None
            q += " AND version = %s"
        row = db.one(c, q + " ORDER BY created_at DESC LIMIT 1", *args)
        if row is None:
            return None
        draft_id = row["id"]
    try:
        d = load_draft(p, draft_id, c)
    except Problem:
        return None
    return d if d["report_id"] == report else None


PAGE_CSS = """.nra-bar{position:sticky;top:0;z-index:10;background:#1d2433;color:#fff;font:14px/1.4 system-ui,sans-serif;
padding:8px 16px;display:flex;flex-wrap:wrap;gap:6px 18px;align-items:center}
.nra-bar a{color:#9cc3ff}.nra-ok{color:#8fe3a2}.nra-bad{color:#ffb4a8}.nra-list{margin:0;padding-left:18px}
@media print{.nra-bar{display:none}}"""


def _bar(d: dict, run: dict | None, versions: list[int], inst: str, report: str) -> str:
    lint = d.get("lint") or {}
    if lint.get("error"):
        lint_txt = f'<span class="nra-bad">lint не выполнен: {html.escape(lint["error"].get("message", ""))}</span>'
    elif lint:
        n = len(lint.get("issues") or [])
        lint_txt = ('<span class="nra-ok">lint чист</span>' if not n else
                    f'<span class="nra-bad">lint: ошибок {n}</span>')
    else:
        lint_txt = "lint — нет"
    checks = d.get("checks") or {}
    if checks.get("ok"):
        ch_txt = '<span class="nra-ok">проверки пройдены</span>'
    elif checks:
        ch_txt = f'<span class="nra-bad">проверки не пройдены: {len(checks.get("failed") or [])}</span>'
    else:
        ch_txt = "проверки — нет"
    links = " ".join(f'<a href="/author/{quote(inst)}/{quote(report)}/v/{v}">{v}</a>' if v != d["version"]
                     else f"<b>{v}</b>" for v in versions)
    src = html.escape(d.get("source") or "—")
    return (f'<div class="nra-bar"><b>Черновик · версия {d["version"]} · данные: {src}</b>{ch_txt}{lint_txt}'
            f'<span>версии: {links}</span></div>')


def _render(p: auth.Principal, inst: str, report: str, n: str | None, draft_id: str | None) -> tuple[int, str]:
    from neral_reports.render import build_html
    with db.pool().conn() as c:
        d = _pick_draft(c, p, report, n, draft_id)
        if d is None:
            return 404, "Черновика нет."
        run = db.one(c, "SELECT status, error_code, error_message, document_id, package_version_id FROM reports.run "
                        "WHERE id = %s", d["run_id"]) if d["run_id"] else None
        versions = [r["version"] for r in db.all_(
            c, "SELECT DISTINCT version FROM reports.author_draft WHERE installation = %s AND report_id = %s "
               "AND author = %s AND deleted_at IS NULL ORDER BY version", inst, report, p.author["name"])]
        doc = db.one(c, "SELECT document FROM reports.document_version WHERE document_id = %s AND version = 1",
                     run["document_id"]) if run and run["document_id"] else None
    bar = _bar(d, run, versions, inst, report)
    if doc is None or not d["rendered_at"]:
        st = (run or {}).get("status", "failed")
        text = ("Черновик ещё считается — обновите страницу позже." if st in ("queued", "running", "succeeded") else
                f"Прогон черновика не удался: {(run or {}).get('error_code') or ''} "
                f"{(run or {}).get('error_message') or ''}")
        body = ('<!doctype html><html lang="ru"><head><meta charset="utf-8"><title>Черновик</title>'
                f"<style>{PAGE_CSS}</style></head><body>{bar}<p style=\"padding:16px\">{html.escape(text)}</p>"
                "<script>document.documentElement.dataset.reportReady='1';</script></body></html>")
        return 200, body
    page = build_html(doc["document"], artifacts.extract(run["package_version_id"]),
                      extra=f"<style>{PAGE_CSS}</style>" + bar.replace(
                          '<div class="nra-bar">', '<div class="nra-bar" id="nra-bar">', 1) +
                      "<script>document.body.prepend(document.getElementById('nra-bar'));</script>")
    return 200, page.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + STRIP_CODE, 1)


async def draft_page(request: Request):
    pp, q = request.path_params, request.query_params
    inst, report = pp["inst"], pp["report"]
    path = f"/author/{quote(inst)}/{quote(report)}"
    code = q.get("code")
    if code:
        res = None
        try:
            res = await anyio.to_thread.run_sync(access.exchange, code)
        except access.CodeUsed:
            pass
        p = await anyio.to_thread.run_sync(_session_principal, res["token"], inst, report) if res else None
        if p is None:
            return _error_page(404, "Ссылка недействительна или уже использована — выполните report open заново.",
                               AUTHOR_HEADERS)
        rest = [(k, v) for k, v in q.multi_items() if k != "code"]
        target = request.url.path + ("?" + "&".join(f"{quote(k)}={quote(v)}" for k, v in rest) if rest else "")
        resp = RedirectResponse(target, status_code=303, headers=AUTHOR_HEADERS)
        exp = access.verify_token(res["token"]).exp if res else None
        resp.set_cookie(COOKIE, res["token"], max_age=max(min(int((exp or 0) - time.time()),
                                                              access.AUTHOR_SESSION_TTL_S), 0),
                        path=path, httponly=True, samesite="strict", secure=request.url.scheme == "https")
        return resp
    token = request.cookies.get(COOKIE)
    p = await anyio.to_thread.run_sync(_session_principal, token, inst, report) if token else None
    if p is None:
        resp = _error_page(404, "Страницы нет.", AUTHOR_HEADERS)
        if token:
            resp.delete_cookie(COOKIE, path=path)
        return resp
    status, body = await anyio.to_thread.run_sync(_render, p, inst, report, pp.get("n"), pp.get("draft_id"))
    if status != 200:
        return _error_page(status, body, AUTHOR_HEADERS)
    return HTMLResponse(body, headers=AUTHOR_HEADERS)


routes = [
    Route("/author/", delivery_page),
    Route("/author/skill.tar.gz", skill_file),
    Route("/author/{name:str}.whl", wheel_file),
    Route("/author/{inst}/{report}", draft_page),
    Route("/author/{inst}/{report}/v/{n}", draft_page),
    Route("/author/{inst}/{report}/d/{draft_id}", draft_page),
]
