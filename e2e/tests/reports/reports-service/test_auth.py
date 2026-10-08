"""М2: токен встраивания, режим public, права, ключ инсталляции, одноразовые коды, CORS (A13–A17, A20)."""

import time

import httpx
import pytest

from lib import jws
from rs_kit import INSTALLATION, doc_values, document_id, problem, public_package

pytestmark = pytest.mark.local

ORIGIN = "https://bi.example.test"
FOREIGN = "https://evil.example.test"


def _claims(**kw):
    return jws.claims(INSTALLATION, scope={"scope_tenant": "t1"}, **kw)


def test_T25_token_rejections(svc):
    other = jws.Ed25519Key("k1")                                 # тот же kid, чужой ключ
    good = _claims()
    bad = {
        "alg none": jws.encode({"alg": "none", "kid": "k1", "typ": "JWT"}, good),
        "HS256 открытым ключом": jws.hs256(svc.key.public_raw, good, "k1"),
        "HS256 base64 ключа": jws.hs256(svc.key.public_b64.encode(), good, "k1"),
        "чужой kid": jws.token(svc.key, good, kid="k9"),
        "чужая подпись": jws.token(other, good),
        "истёк exp": jws.token(svc.key, _claims(ttl=-120)),
        "чужой aud": jws.token(svc.key, _claims(aud="gateway")),
        "срок > 15 мин": jws.token(svc.key, _claims(ttl=3600)),
        "nbf в будущем": jws.token(svc.key, _claims(nbf=int(time.time()) + 600)),
        "чужая инсталляция": jws.token(svc.key, jws.claims("other", scope={"scope_tenant": "t1"})),
        "битая подпись": jws.token(svc.key, good)[:-6] + "AAAAAA",
        "без токена": None,
    }
    for name, tok in bad.items():
        with svc.client(tok) as c:
            r = svc.start_run(c)
        assert r.status_code == 401, f"{name}: {r.status_code} {r.text[:200]}"
        problem(r, 401, "unauthenticated")
    assert not svc.stub.requests, "отклонённый токен запустил прогон"
    with svc.client(jws.token(svc.key, good)) as c:
        assert svc.start_run(c).status_code == 202


def _public(service_factory, demo: bool = False, per_ip: int = 100):
    svc = service_factory()
    svc.add_package()
    pub = public_package()
    pub.files["report.yaml"]["id"] = "sales_public"
    svc.add_package(pub, "sales_public")
    svc.write_installation(mode="public", demo=demo, keys={},
                           limits={"runs_parallel": 2, "public_runs_per_ip_hour": per_ip})
    return svc.start()


def _public_token(svc) -> str:
    r = httpx.post(svc.url + "/v1/public/token", json={"installation": INSTALLATION})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_T26_public_mode_rules(service_factory):
    svc = _public(service_factory)
    tok = _public_token(svc)
    with svc.client(tok) as c:
        problem(svc.start_run(c, report="sales_change"), 403, "forbidden")
        run = svc.run_ok(c, report="sales_public")
        did = document_id(run)
        doc = c.get(f"/v1/documents/{did}/versions/1").json()["document"]
        r = c.put(f"/v1/documents/{did}/versions", json={"base_version": 1, "document": doc})
        problem(r, 403, "forbidden")
        problem(c.get(f"/v1/runs/{run['run_id']}/trace"), 403, "forbidden")


def test_T27_public_demo_allows_personal_edit(service_factory):
    svc = _public(service_factory, demo=True)
    with svc.client(_public_token(svc)) as c:
        did = document_id(svc.run_ok(c, report="sales_public"))
        doc = c.get(f"/v1/documents/{did}/versions/1").json()["document"]
        r = c.put(f"/v1/documents/{did}/versions", json={"base_version": 1, "document": doc})
        assert r.status_code in (200, 201), r.text
    with svc.client(_public_token(svc)) as other:
        r = other.get(f"/v1/documents/{did}")
        assert r.status_code in (403, 404), "правка анонима видна другому анониму"


def test_T28_public_rate_limit(service_factory):
    svc = _public(service_factory, per_ip=2)
    codes = []
    for _ in range(3):
        with svc.client(_public_token(svc)) as c:
            codes.append(svc.start_run(c, report="sales_public"))
    assert [r.status_code for r in codes[:2]] == [202, 202], [r.text for r in codes]
    problem(codes[2], 429, "rate_limited")


def test_T29_roles_and_reports_claim(svc):
    with svc.client(svc.token(roles=("viewer",))) as c:
        run = svc.run_ok(c)
        did = document_id(run)
        doc = c.get(f"/v1/documents/{did}/versions/1").json()["document"]
        problem(c.put(f"/v1/documents/{did}/versions", json={"base_version": 1, "document": doc}), 403, "forbidden")
        problem(c.get(f"/v1/runs/{run['run_id']}/trace"), 403, "forbidden")
    with svc.client(svc.token(reports=("other_report",))) as c:
        problem(svc.start_run(c), 403, "forbidden")


def test_T30_scope_isolation(svc):
    with svc.client(svc.token(sub="u1", scope={"scope_tenant": "t1"})) as c1:
        d1 = document_id(svc.run_ok(c1))
    with svc.client(svc.token(sub="u2", scope={"scope_tenant": "t2"})) as c2:
        d2 = document_id(svc.run_ok(c2, params={"current": "2026-02", "previous": "2026-01"}))
        text = c2.get(f"/v1/documents/{d2}/versions/1").text
        assert "7000" in text.replace(" ", "").replace(" ", "") or "7 000" in text, "отчёт t2 без данных t2"
        assert c2.get(f"/v1/documents/{d1}").status_code in (403, 404), "документ чужой области читается"


def test_T31_server_key(svc):
    with svc.client(server_key=True) as c:
        svc.run_ok(c)
    with httpx.Client(base_url=svc.url, headers={"Authorization": "Bearer rk-wrong-" + "0" * 32}) as c:
        problem(svc.start_run(c), 401, "unauthenticated")
    with svc.client(svc.token(roles=("viewer", "editor", "debugger"))) as c:
        problem(c.post("/v1/admin/packages:sync"), 403, "forbidden")


def test_T32_code_single_use(svc):
    tok = svc.token()
    with svc.client(tok) as c:
        did = document_id(svc.run_ok(c))
        link = c.post("/v1/codes", json={"kind": "link", "document_id": did})
        assert link.status_code in (200, 201) and link.json()["code"], link.text
        r = c.post("/v1/codes", json={"kind": "session"})
        assert r.status_code in (200, 201), r.text
        code = r.json()["code"]
    first = httpx.post(svc.url + "/v1/codes:exchange", json={"code": code})
    assert first.status_code == 200, first.text
    problem(httpx.post(svc.url + "/v1/codes:exchange", json={"code": code}), 409, "code_used")


def test_T33_cors_only_installation_origins(service_factory):
    svc = service_factory(origins=(ORIGIN,)).start()
    pre = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type"}
    ok = httpx.options(svc.url + "/v1/runs", headers={"Origin": ORIGIN, **pre})
    bad = httpx.options(svc.url + "/v1/runs", headers={"Origin": FOREIGN, **pre})
    assert ok.headers.get("access-control-allow-origin") == ORIGIN, ok.headers
    assert bad.headers.get("access-control-allow-origin") not in (FOREIGN, "*"), bad.headers
    with svc.client(None, Origin=ORIGIN) as c:                    # Origin — не удостоверение
        problem(svc.start_run(c), 401, "unauthenticated")


def test_T34_embed_frame_ancestors(service_factory):
    svc = service_factory(origins=(ORIGIN,)).start()
    r = httpx.get(svc.url + "/embed/sales_change", params={"mode": "inline"})
    csp = r.headers.get("content-security-policy", "")
    assert "frame-ancestors" in csp and ORIGIN in csp and FOREIGN not in csp and "*" not in csp.split(
        "frame-ancestors", 1)[1].split(";")[0], csp
    for path in ("/embed/sales_change", "/r/x", "/documents/x"):
        h = httpx.get(svc.url + path).headers
        assert h.get("referrer-policy") == "no-referrer", f"{path}: {h.get('referrer-policy')}"
