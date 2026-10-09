"""service-contract: проверки по отслеживаемым файлам репозиториев — T3, T11, T13, T16.

Без стенда: `git grep` по рабочему дереву `REPORTS_REPO`, чтение документов `DEVOPS_REPO`, `caddy adapt` образом входа (есть локально).
"""

import json
import os
import re
from pathlib import Path

import pytest

from lib.fakehost import EDGE_IMAGE
from lib.sh import run, step
from sc_kit import PUBLIC_PATHS, repo

pytestmark = [pytest.mark.local]

# значения площадки A2 и настройки собственного TLS, которых в сервисе быть не должно (A3)
PLATFORM_VALUES = ["reports.neral.tech", "/srv/reports", "ACME_EMAIL", "TLS_MODE"]
OWN_ALERTS = ["ReportsDown", "PostgresDown", "RunsFailingHigh", "RunQueueStuck"]
HOST_ALERTS = re.compile(r"alert:\s*(DiskUsage\w*|CertExpiringSoon)\b")
CONTRACT_FIELDS = ["SERVICE_DOMAIN", "SERVICE_URL", "SERVICE_PORT", "DATA_DIR", "COMPOSE_PROJECT",
                   "DEPLOY_HOST", "DEPLOY_SSH_KEY", "DEPLOY_KNOWN_HOSTS", "S3_BUCKET_SNAPSHOT"]


def devops() -> Path:
    v = os.environ.get("DEVOPS_REPO")
    if not v:
        raise AssertionError("не задано DEVOPS_REPO: путь к рабочему дереву neral-devops")
    return Path(v).resolve()


def _grep(root: Path, *args: str) -> str:
    return run(["git", "-C", root, "grep", "-n", *args, "--", ".", ":!tasks", ":!docs"], check=False).out


def _edge_site(caddyfile: Path, domain: str) -> dict:
    """Маршрут сайта во входе по разобранному конфигу (`caddy adapt` образа входа): пути, апстримы, ответ прочему."""
    assert run(["docker", "image", "inspect", EDGE_IMAGE], check=False).code == 0, \
        f"нет образа входа {EDGE_IMAGE}: первичное скачивание — по команде владельца (docker pull {EDGE_IMAGE})"
    r = run(["docker", "run", "--rm", "--pull", "never", "-v", f"{caddyfile}:/etc/caddy/Caddyfile:ro", EDGE_IMAGE,
             "caddy", "adapt", "--config", "/etc/caddy/Caddyfile"], check=False)
    assert r.code == 0, f"caddy adapt не разобрал {caddyfile}\n{r.describe()}"
    servers = json.loads(r.out)["apps"]["http"]["servers"]
    site = {"paths": [], "upstreams": [], "fallback": None, "forwarded_headers": [], "order": [],
            "trusted_proxies": [s.get("trusted_proxies") for s in servers.values() if s.get("trusted_proxies")]}

    def walk(routes: list, paths: list | None) -> None:
        for rt in routes:
            m = [p for mt in rt.get("match", []) for p in mt.get("path", [])] or paths
            for h in rt.get("handle", []):
                if h["handler"] == "subroute":
                    walk(h.get("routes", []), m)
                elif h["handler"] == "reverse_proxy":
                    site["order"].append("proxy")
                    site["paths"] = sorted(set(site["paths"]) | set(m or ["*"]))
                    site["upstreams"] += [u["dial"] for u in h.get("upstreams", [])]
                    if h.get("trusted_proxies"):
                        site["trusted_proxies"].append(h["trusted_proxies"])
                    req = h.get("headers", {}).get("request", {})
                    forged = [k for op in ("set", "add") for k in req.get(op, {}) if k.lower().startswith("x-forwarded")]
                    site["forwarded_headers"] += forged
                elif h["handler"] == "static_response":
                    site["order"].append(f"respond {m or '*'}")
                    if not m:
                        site["fallback"] = int(h.get("status_code", 200))

    for srv in servers.values():
        for rt in srv.get("routes", []):
            if any(domain in mt.get("host", []) for mt in rt.get("match", [])):
                walk(rt.get("handle", [{}])[0].get("routes", []), None)
    assert site["upstreams"], f"во входе нет маршрута {domain}"
    return site


def test_T3_no_platform_values_in_service():
    """A3 (R8): в отслеживаемых файлах reports вне tasks/ и docs/ нет значений площадки и своего TLS."""
    step("T3: git grep значений площадки в reports: %s", ", ".join(PLATFORM_VALUES))
    found = {v: _grep(repo(), "-F", "-e", v).splitlines() for v in PLATFORM_VALUES}
    found = {k: v[:5] for k, v in found.items() if v}
    assert not found, "значения площадки в сервисе:\n" + "\n".join(f"{k}: {v}" for k, v in found.items())


def test_T11_alerts_service_only():
    """A10 (R12): правила мониторинга — только о сервисе; хост и сертификат — забота площадки."""
    step("T11: правила мониторинга reports")
    rules = _grep(repo(), "-F", "-e", "alert:")
    host = HOST_ALERTS.findall(rules)
    assert not host, f"правила площадки в сервисе: {sorted(set(host))}"
    missing = [a for a in OWN_ALERTS if not re.search(rf"alert:\s*{a}\b", rules)]
    assert not missing, f"нет правил сервиса: {missing}"


def test_T13_contract_documents():
    """A11 (R1–R5), автоматическая часть: контракт 1.0.0, таблица значений, паспорт, настоящий вход, внесение в CI."""
    d = devops()
    step("T13: contract.md, таблица значений, паспорт A2 в %s", d)
    contract = d / "contract.md"
    assert contract.exists(), "нет contract.md в корне neral-devops (R1)"
    text = contract.read_text(encoding="utf-8")
    assert re.search(r"\b1\.0\.0\b", text), "у контракта нет версии 1.0.0 (R1)"
    missing = [f for f in CONTRACT_FIELDS if f not in text]
    assert not missing, f"в контракте нет полей: {missing}"
    readme = (d / "README.md").read_text(encoding="utf-8")
    row = next((ln for ln in readme.splitlines() if "reports.neral.tech" in ln), "")
    for v in ("/srv/reports", "neral-reports", "1.0.0", *PUBLIC_PATHS):
        assert v in row, f"в строке reports таблицы R2 нет {v}: {row!r}"
    port = next((c.strip(" `") for c in row.split("|") if re.fullmatch(r"\s*`?\d{4,5}`?\s*", c)), None)
    assert port, f"в строке reports таблицы R2 нет порта: {row!r}"
    passport = (d / "servers" / "a2-demo" / "README.md").read_text(encoding="utf-8")
    for v in ("29.9.0", "5.6.0", "userland-proxy"):
        assert v in passport, f"в паспорте A2 нет {v} (R5)"
    step("T13: настоящий edge/Caddyfile через caddy adapt")
    site = _edge_site(d / "servers" / "a2-demo" / "edge" / "Caddyfile", "reports.neral.tech")
    assert site["paths"] == sorted(PUBLIC_PATHS), f"вход пропускает не публичные пути reports: {site['paths']} (R3)"
    assert site["upstreams"] == [f"127.0.0.1:{port}"], f"вход ведёт reports не на порт таблицы {port}: {site} (R3)"
    assert site["fallback"] == 404, f"прочие пути reports — не 404: {site} (R3)"
    # маршруты адаптированного конфига исполняются по порядку: ответ до прокси перекрыл бы сервис
    assert site["order"][0] == "proxy", f"во входе ответ стоит раньше прокси reports: {site['order']} (R3)"
    assert not site["trusted_proxies"], "вход доверяет присланному X-Forwarded-For (trusted_proxies, гарантия 3.2)"
    assert not site["forwarded_headers"], f"вход переопределяет X-Forwarded-*: {site['forwarded_headers']} (гарантия 3.2)"
    gh = (d / "servers" / "a2-demo" / "set-gh-secrets.py").read_text(encoding="utf-8")
    assert all(f in gh for f in ("SERVICE_URL", "SERVICE_PORT", "DATA_DIR", "COMPOSE_PROJECT")), \
        "set-gh-secrets.py не вносит переменные контракта (R4)"


def test_T16_set_gh_secrets_fails_loud_without_values(tmp_path):
    """R4: vars — через `gh variable set`; ошибка записи — ненулевой код выхода; значения (и в тексте ошибки gh) не
    печатаются. Копия скрипта с выдуманным inventory.env по шаблону и подменённым gh — без настоящих ключей и сети."""
    src = devops() / "servers" / "a2-demo"
    work, keys, bin_ = tmp_path / "a2", tmp_path / "keys", tmp_path / "bin"
    for d in (work, keys, bin_):
        d.mkdir()
    (work / "set-gh-secrets.py").write_text((src / "set-gh-secrets.py").read_text(encoding="utf-8"), encoding="utf-8")
    secret = "e2e-s3-secret-" + os.urandom(6).hex()
    fakes, inv = [secret], []
    for ln in (src / "inventory.env.example").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Z0-9_]+)=", ln)
        if not m:
            continue
        k = m.group(1)
        if k == "KEYS_DIR":
            v = str(keys)
        elif k == "S3_ENV_FILE":
            v = "s3.env"
            (keys / v).write_text(f"S3_ENDPOINT=http://127.0.0.1:9\nS3_ACCESS_KEY=e2e-access\nS3_SECRET_KEY={secret}\n")
        elif k.endswith("_FILE"):
            v, key = "f-" + k.lower(), "e2e-key-" + os.urandom(6).hex()
            (keys / v).write_text(f"-----BEGIN FAKE-----\n{key}\n-----END FAKE-----\n")
            fakes.append(key)
        else:
            v = f"e2e-{k.lower()}-{os.urandom(3).hex()}"
            if k in ("HOST_PUBLIC_IP", "HOST_PRIVATE_IP"):
                fakes.append(v)
        inv.append(f"{k}={v}")
    (work / "inventory.env").write_text("\n".join(inv) + "\n")
    log = tmp_path / "gh.log"
    (bin_ / "gh").write_text(f"""#!/bin/sh
val=$(cat)
echo "$*" >> {log}
[ -n "$GH_FAIL" ] && case " $* " in *" $GH_FAIL "*) echo "HTTP 422: invalid value $val" >&2; exit 1;; esac
exit 0
""")
    (bin_ / "gh").chmod(0o755)

    def sgs(fail: str = ""):
        return run(["python3", "-I", str(work / "set-gh-secrets.py")], cwd=work, check=False,
                   env={"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path), "GH_FAIL": fail})

    step("T16: set-gh-secrets.py на подменённом gh — запись без ошибок")
    ok = sgs()
    calls = log.read_text() if log.exists() else ""
    assert ok.code == 0, f"запись без ошибок не прошла\n{ok.describe()}"
    for f in ("SERVICE_URL", "SERVICE_PORT", "DATA_DIR", "COMPOSE_PROJECT"):
        assert re.search(rf"^variable set {f}\b", calls, re.M), f"{f} не вносится переменной (gh variable set):\n{calls}"
    step("T16: gh отказывает на S3_SECRET_KEY — ждём ненулевой код без значений в выводе")
    bad = sgs("S3_SECRET_KEY")
    assert bad.code != 0, f"ошибка записи gh не дала ненулевой код выхода (R4)\n{bad.describe()}"
    leaked = [v for v in fakes if v in ok.text + bad.text]
    assert not leaked, f"скрипт напечатал значения: {leaked} (R4)"
