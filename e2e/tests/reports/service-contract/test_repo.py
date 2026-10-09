"""service-contract: проверки по отслеживаемым файлам репозиториев — T3, T11, T13.

Без стенда и сети: `git grep` по рабочему дереву `REPORTS_REPO` и чтение документов `DEVOPS_REPO`.
"""

import os
import re
from pathlib import Path

import pytest

from lib.sh import run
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


def test_T3_no_platform_values_in_service():
    """A3 (R8): в отслеживаемых файлах reports вне tasks/ и docs/ нет значений площадки и своего TLS."""
    found = {v: _grep(repo(), "-F", "-e", v).splitlines() for v in PLATFORM_VALUES}
    found = {k: v[:5] for k, v in found.items() if v}
    assert not found, "значения площадки в сервисе:\n" + "\n".join(f"{k}: {v}" for k, v in found.items())


def test_T11_alerts_service_only():
    """A10 (R12): правила мониторинга — только о сервисе; хост и сертификат — забота площадки."""
    rules = _grep(repo(), "-F", "-e", "alert:")
    host = HOST_ALERTS.findall(rules)
    assert not host, f"правила площадки в сервисе: {sorted(set(host))}"
    missing = [a for a in OWN_ALERTS if not re.search(rf"alert:\s*{a}\b", rules)]
    assert not missing, f"нет правил сервиса: {missing}"


def test_T13_contract_documents():
    """A11 (R1–R5), автоматическая часть: контракт 1.0.0, таблица значений, паспорт, вход, внесение в CI."""
    d = devops()
    contract = d / "contract.md"
    assert contract.exists(), "нет contract.md в корне neral-devops (R1)"
    text = contract.read_text(encoding="utf-8")
    assert re.search(r"\b1\.0\.0\b", text), "у контракта нет версии 1.0.0 (R1)"
    missing = [f for f in CONTRACT_FIELDS if f not in text]
    assert not missing, f"в контракте нет полей: {missing}"
    readme = (d / "README.md").read_text(encoding="utf-8")
    row = next((ln for ln in readme.splitlines() if "reports.neral.tech" in ln), "")
    for v in ("8090", "/srv/reports", "neral-reports", "/widget/*"):
        assert v in row, f"в строке reports таблицы R2 нет {v}: {row!r}"
    passport = (d / "servers" / "a2-demo" / "README.md").read_text(encoding="utf-8")
    for v in ("29.9.0", "5.6.0", "userland-proxy"):
        assert v in passport, f"в паспорте A2 нет {v} (R5)"
    caddy = (d / "servers" / "a2-demo" / "edge" / "Caddyfile").read_text(encoding="utf-8")
    m = re.search(r"^reports\.neral\.tech[^\n]*\{\n(.*?)^\}", caddy, re.M | re.S)  # блок сайта reports
    site = m.group(1) if m else ""
    absent = [p for p in PUBLIC_PATHS if p not in site]
    assert site and not absent, f"вход не пропускает публичные пути reports: {absent} (R3)"
    gh = (d / "servers" / "a2-demo" / "set-gh-secrets.py").read_text(encoding="utf-8")
    assert all(f in gh for f in ("SERVICE_URL", "SERVICE_PORT", "DATA_DIR", "COMPOSE_PROJECT")), \
        "set-gh-secrets.py не вносит переменные контракта (R4)"
