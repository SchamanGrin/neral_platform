"""service-contract: выкатка `reports` на площадку по контракту — T1, T2, T4–T10.

Тестовый сервер изображает площадку: каталог данных — обычный каталог, вход Caddy перед `127.0.0.1:${SERVICE_PORT}`.
Сторонние образы compose Docker внутри тестового сервера скачивает сам (~0,4 ГБ на сервер, как T52 `reports-service`):
перенос с хоста теряет digest, по которому их закрепляет compose.
"""

import json

import pytest

from lib.sh import run
from sc_kit import INSTALLATION, PER_IP, PUBLIC_REPORT, REQUIRED, derived_image

pytestmark = [pytest.mark.local, pytest.mark.destructive]

BANNED = {"caddy", "node-exporter", "blackbox-exporter"}


def _ok(r) -> None:
    assert r.code == 0, "выкатка не прошла\n" + r.describe()


def _volume_device(p, name: str) -> str:
    v = json.loads(p.host.sh(f"docker volume inspect {name}").out)[0]
    return (v.get("Options") or {}).get("device") or ""


# --- на одной выкатке базового тега -------------------------------------------------------------------------

def test_T1_only_service_port_no_infra(deployed):
    """A1 (R6, R8): выкатка по полям контракта; наружу — только 127.0.0.1:SERVICE_PORT; без Caddy и экспортёров хоста."""
    p, r = deployed
    _ok(r)
    cs = p.project_containers()
    assert cs, f"нет контейнеров проекта compose {p.project}: имя проекта не из COMPOSE_PROJECT"
    assert not BANNED & set(cs), f"в рабочей схеме инфраструктура площадки: {sorted(BANNED & set(cs))}"
    assert not [n for n, c in cs.items() if c["Config"]["Image"].startswith("caddy")], "в схеме сервиса есть Caddy"
    binds = sorted({(b["HostIp"], b["HostPort"]) for c in p.all_compose_containers().values()
                    for bs in (c["NetworkSettings"]["Ports"] or {}).values() if bs for b in bs})
    assert binds == [("127.0.0.1", str(p.port))], f"опубликованные порты хоста: {binds}, ждали 127.0.0.1:{p.port}"
    for name, c in cs.items():
        allowed = (p.data_dir, c["Config"]["Labels"].get("com.docker.compose.project.working_dir") or p.data_dir)
        for m in c["Mounts"]:
            if m["Type"] == "bind":
                assert m["Source"].startswith(allowed), f"{name}: монтирование хоста вне DATA_DIR: {m['Source']}"
        for net in c["NetworkSettings"]["Networks"]:
            label = json.loads(p.host.sh(f"docker network inspect {net}").out)[0]["Labels"] or {}
            assert label.get("com.docker.compose.project") == p.project, f"{name} в чужой сети {net}"
    leaked = [k for k, v in p.secrets.items() if v in r.text] + (["server_key"] if p.server_key in r.text else [])
    assert not leaked, f"в выводе выкатки значения секретов: {leaked}"


def test_T4_data_dir_plain_dir_holds_data(deployed):
    """A4 (R9): DATA_DIR — обычный каталог, выкатка проходит; постоянные данные — в DATA_DIR."""
    p, r = deployed
    assert p.host.sh(f"mountpoint -q {p.data_dir}", check=False).code != 0, "предусловие: DATA_DIR — не точка монтирования"
    _ok(r)
    assert p.host.sh(f"find {p.data_dir} -name PG_VERSION").out.strip(), "данных Postgres нет в DATA_DIR"
    outside = []
    for name, c in p.project_containers().items():
        for m in c["Mounts"]:
            if m["Type"] == "volume" and not _volume_device(p, m["Name"]).startswith(p.data_dir):
                outside.append(f"{name}:{m['Destination']}")
    assert not outside, f"постоянные тома вне DATA_DIR: {outside}"


def test_T6_smoke_through_edge(deployed, tag):
    """A5 (R10, R3): через вход — версия тега, API и виджет доходят до сервиса, /metrics — 404; на хосте — тот же тег."""
    p, r = deployed
    _ok(r)
    assert p.local_health()["version"] == tag
    with p.client() as c:
        h = c.get("/health")
        assert h.status_code == 200 and h.json()["version"] == tag, h.text
        assert c.post("/v1/runs").status_code == 401, "POST /v1/runs без ключа через вход — не 401"
        assert c.get("/widget/neral-report.js").status_code == 200
        assert c.get("/metrics").status_code == 404, "/metrics виден через вход"


def test_T10_forged_xff_does_not_split_limit(deployed):
    """A8 (R11): подделанный X-Forwarded-For не меняет адрес для лимита public; другой клиент считается отдельно.

    Два настоящих источника: машина прогона и сам тестовый сервер (запрос ко входу с 127.0.0.1). Сервис, который
    не читает X-Forwarded-For, видит у обоих один адрес сети Docker — и отказывает второму клиенту.
    """
    p, r = deployed
    _ok(r)
    with p.client(Authorization=f"Bearer {p.server_key}") as c:
        s = c.post("/v1/admin/packages:sync")
        assert s.status_code == 200 and s.json().get("status") == "succeeded", s.text
    codes = []
    with p.client() as c:
        for i in range(PER_IP + 1):
            t = c.post("/v1/public/token", json={"installation": INSTALLATION})
            assert t.status_code == 200, t.text
            run_ = c.post("/v1/runs", json={"report": PUBLIC_REPORT},
                          headers={"Authorization": f"Bearer {t.json()['token']}",
                                   "X-Forwarded-For": f"203.0.113.{10 + i}"})
            codes.append(run_.status_code)
    assert codes == [202] * PER_IP + [429], f"лимит {PER_IP}/ч с одного клиента обойдён подделкой адреса: {codes}"
    other = p.edge_from_host("/v1/public/token", {"installation": INSTALLATION})
    assert other["code"] == 200, other
    other = p.edge_from_host("/v1/runs", {"report": PUBLIC_REPORT}, token=json.loads(other["body"])["token"])
    assert other["code"] == 202, f"второй клиент упёрся в лимит первого — адрес клиента не различается: {other}"


# --- отказы до обращения к машине ----------------------------------------------------------------------------

def test_T2_missing_contract_field_stops_before_ssh(platform_factory, tag):
    """A2 (R8, 3.4): без входа make deploy (отображение поля контракта) — ошибка с его именем, на сервер не заходит."""
    p = platform_factory(edge=False)
    bad = []
    for mapped in REQUIRED.values():
        before = p.ssh_logins()
        r = p.deploy(tag, drop=(mapped,))
        if r.code == 0:
            bad.append(f"{mapped}: выкатка прошла")
        elif mapped not in r.text:
            bad.append(f"{mapped}: в сообщении нет имени входа — {r.text.strip()[-200:]}")
        if p.ssh_logins() != before:
            bad.append(f"{mapped}: выкатка зашла на сервер")
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("data", ["none", "readonly", "small"])
def test_T5_host_not_ready(platform_factory, tag, data):
    """R9, «Поведение при сбоях»: нет DATA_DIR / нет записи / мало места — «машина не готова», машина не тронута."""
    p = platform_factory(data, edge=False)
    r = p.deploy(tag)
    assert r.code != 0, f"выкатка на непригодный DATA_DIR ({data}) прошла"
    assert "не готова" in r.text and p.data_dir in r.text, f"нет причины отказа с DATA_DIR ({data}):\n{r.describe()}"
    assert not p.host.inner(), "контейнеры запущены до проверки машины"
    assert not [i for i in p.host.images() if i.startswith("neral-reports/")], "образ доставлен до проверки машины"


# --- сбои после переключения -----------------------------------------------------------------------------------

def test_T7_broken_image_rolls_back(platform_factory, tag, tmp_path):
    """A6 (R10 а): сломанный образ — откат; через вход отвечает прежний тег."""
    p = platform_factory()
    _ok(p.deploy(tag))
    r = p.deploy(derived_image(tag, "broken", tmp_path, broken=True))
    assert r.code != 0, "выкатка сломанного образа завершилась успехом"
    assert p.local_health()["version"] == tag
    with p.client() as c:
        assert c.get("/health").json()["version"] == tag, "после отката через вход отвечает не прежний тег"


def test_T8_edge_failure_no_rollback(platform_factory, tag, tmp_path):
    """A7 (R10 б): вход не пропускает сервис — ошибка без отката, новый тег подтверждён."""
    p = platform_factory()
    _ok(p.deploy(tag))
    nxt = derived_image(tag, "next", tmp_path)
    p.host.edge_route(False)
    r = p.deploy(nxt)
    assert r.code != 0, "выкатка при неисправном входе завершилась успехом"
    assert p.local_health()["version"] == nxt, "сервис откачен из-за неисправного входа"
    p.host.edge_route(True)
    with p.client() as c:
        assert c.get("/health").json()["version"] == nxt
    # подтверждён — значит, следующий сбой откатывает на него, а не на базовый тег
    r = p.deploy(derived_image(tag, "broken", tmp_path, broken=True))
    assert r.code != 0
    assert p.local_health()["version"] == nxt, "новый тег не подтверждён: откат ушёл на прежний"


def test_T9_busy_port_rolls_back(platform_factory, tag, tmp_path):
    """«Поведение при сбоях»: SERVICE_PORT занят другим процессом — up не проходит, откат на подтверждённый релиз."""
    p = platform_factory()
    _ok(p.deploy(tag))
    busy = p.port + 1
    run(["docker", "exec", "-d", p.host.name, "nc", "-lk", "-s", "127.0.0.1", "-p", str(busy)])
    assert p.host.sh(f"nc -z 127.0.0.1 {busy}", check=False).code == 0, "предусловие: порт не занят"
    r = p.deploy(derived_image(tag, "next", tmp_path), REPORTS_PORT=str(busy))
    assert r.code != 0, "выкатка на занятый порт завершилась успехом"
    assert p.local_health()["version"] == tag
    with p.client() as c:
        assert c.get("/health").json()["version"] == tag, "после отказа через вход отвечает не подтверждённый тег"
