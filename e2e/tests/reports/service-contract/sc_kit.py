"""Набор приёмки service-contract: выкатка `reports` на тестовый сервер, изображающий площадку по контракту.

Площадка (`lib/fakehost`): Docker, пользователь deploy, каталог данных `DATA_DIR` (обычный каталог, не точка
монтирования), общий вход Caddy на 443 с внутренним CA перед `127.0.0.1:${SERVICE_PORT}` (контракт, раздел 3.2).
Сервис получает только поля контракта (раздел 3.1) в отображении workflow reports (раздел 3.4):
`REPORTS_DOMAIN`, `REPORTS_URL`, `REPORTS_PORT`, `DATA_DIR`, `COMPOSE_PROJECT` — плюс доступ выкатки, S3 и секреты
самого сервиса. Значения намеренно не совпадают с A2 (`/srv/reports`, 8090, `neral-reports`): зашитое значение площадки
в сервисе тест ловит.

Дымовая проверка выкатки через `SERVICE_URL` (R10 б) идёт с машины прогона — ей передаётся корень CA входа
стандартными переменными `CURL_CA_BUNDLE` и `SSL_CERT_FILE` (на A2 сертификат публичный, переменные не нужны).
"""

import hashlib
import json
import os
import secrets
import shutil
import ssl
from pathlib import Path

import httpx

from lib import fakehost as fh
from lib.sh import register_secret, run, step

# публичные пути reports — таблица R2 devops (сервис объявляет, площадка вносит во вход)
PUBLIC_PATHS = ["/health", "/v1/*", "/widget/*", "/embed/*", "/r/*", "/documents/*", "/static/*"]
INSTALLATION = "inst"
PUBLIC_REPORT = "sales_public"
PER_IP = 3                                  # public_runs_per_ip_hour инсталляции теста (A8)
IMAGE = "neral-reports/service"
# поля контракта в отображении reports (раздел 3.4) — обязательные входы make deploy (A2)
REQUIRED = {"SERVICE_URL": "REPORTS_URL", "SERVICE_PORT": "REPORTS_PORT", "DATA_DIR": "DATA_DIR",
            "COMPOSE_PROJECT": "COMPOSE_PROJECT"}


def repo() -> Path:
    v = os.environ.get("REPORTS_REPO")
    if not v:
        raise AssertionError("не задано REPORTS_REPO: путь к рабочему дереву neral-reports")
    return Path(v).resolve()


def reports_tag() -> str:
    tag = os.environ.get("REPORTS_TAG")
    if not tag:
        raise AssertionError("не задан REPORTS_TAG: образ собирает владелец (`make build` в neral-reports)")
    if run(["docker", "image", "inspect", f"{IMAGE}:{tag}"], check=False).code != 0:
        raise AssertionError(f"нет образа {IMAGE}:{tag}: сборка — по команде владельца")
    return tag


_DERIVED: list[str] = []


def derived_image(tag: str, suffix: str, tmp: Path, broken: bool = False) -> str:
    """Образ-наследник локального тега, без скачивания: `-broken` падает при старте, иначе — другая версия /health.
    Тег уникален на вызов и удаляется после теста (`remove_derived`): параллельные тесты не делят образ (stand-speed R13)."""
    new = f"{tag}-{suffix}-{secrets.token_hex(3)}"
    _DERIVED.append(f"{IMAGE}:{new}")
    step("образ-наследник %s (%s, без скачивания)", new, "падает при старте" if broken else "другая версия /health")
    d = tmp / f"img-{suffix}"
    d.mkdir(exist_ok=True)
    tail = 'ENTRYPOINT ["false"]' if broken else f"ENV REPORTS_VERSION={new}"
    (d / "Dockerfile").write_text(f"FROM {IMAGE}:{tag}\n{tail}\n")
    run(["docker", "build", "-q", "-t", f"{IMAGE}:{new}", str(d)])
    return new


def remove_derived() -> None:
    while _DERIVED:
        run(["docker", "rmi", "-f", _DERIVED.pop()], check=False)


class Platform:
    """Тестовый сервер-площадка с входом и значениями полей контракта для одного сервиса."""

    def __init__(self, tmp: Path, data: str = "dir", edge: bool = True):
        if not fh.image_exists():
            raise AssertionError(f"нет образа тестового сервера {fh.IMAGE}: сборка — по команде владельца "
                                 f"(`docker build -t {fh.IMAGE} lib/fakehost`, основа docker:29-dind)")
        sid = fh.short_id()
        self.data_dir = f"/srv/e2e-data-{sid}"
        self.project = f"e2e-reports-{sid}"
        self.port = 18000 + int(sid[:4], 16) % 1000
        self.tmp = tmp
        tmp.mkdir(parents=True, exist_ok=True)
        step("площадка: тестовый сервер, DATA_DIR=%s (%s), проект %s, порт %d", self.data_dir, data, self.project,
             self.port)
        self.host = fh.FakeHost(tmp, data, data_dir=self.data_dir)
        self.ca: Path | None = None
        if edge:
            step("площадка: вход Caddy на 443 → 127.0.0.1:%d, пути %s", self.port, " ".join(PUBLIC_PATHS))
            self.host.start_edge(self.port, PUBLIC_PATHS)
            self.ca = self.host.edge_ca()
        self.server_key = "rk-e2e-" + secrets.token_hex(16)
        self.secrets = {"PGPASSWORD": secrets.token_hex(12), "LLM_API_KEY": "sk-e2e-" + secrets.token_hex(12),
                        "S3_ACCESS_KEY": "e2e" + secrets.token_hex(4), "S3_SECRET_KEY": secrets.token_hex(16)}
        for v in [self.server_key, *self.secrets.values()]:
            register_secret(v)
        self.s3_endpoint: str | None = None

    @property
    def url(self) -> str:
        return f"https://localhost:{self.host.https_port}"

    def env(self, tag: str, **over: str) -> dict[str, str]:
        if self.s3_endpoint is None:
            self.s3_endpoint = self.host.start_versity(self.secrets["S3_ACCESS_KEY"], self.secrets["S3_SECRET_KEY"])
        h = self.host
        e = {
            "DEPLOY_HOST": "127.0.0.1", "DEPLOY_PORT": str(h.ssh_port), "DEPLOY_USER": "deploy",
            "DEPLOY_SSH_KEY_FILE": str(h.key), "DEPLOY_KNOWN_HOSTS_FILE": str(h.known_hosts),
            "REPORTS_DOMAIN": "localhost", "REPORTS_URL": self.url, "REPORTS_PORT": str(self.port),
            "DATA_DIR": self.data_dir, "COMPOSE_PROJECT": self.project, "REPORTS_TAG": tag,
            "S3_ENDPOINT": self.s3_endpoint, "S3_REGION": "us-east-1", "S3_BUCKET_SNAPSHOT": "e2e-snapshots",
            "LLM_BASE_URL": "http://127.0.0.1:9/v1", **self.secrets,
        }
        if self.ca:
            e |= {"CURL_CA_BUNDLE": str(self.ca), "SSL_CERT_FILE": str(self.ca)}
        e.update(over)
        return e

    def deploy(self, tag: str, drop: tuple[str, ...] = (), **over: str):
        skip = ("REPORTS_", "SERVICE_", "TLS_", "ACME_")              # значения площадки — только из полей контракта
        env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith(skip)}
        env |= {k: v for k, v in self.env(tag, **over).items() if k not in drop}
        env["REPORTS_TAG"] = tag
        changed = ", ".join([f"без {d}" for d in drop] + [f"{k}={v}" for k, v in over.items()])
        step("make deploy %s%s", tag, f" ({changed})" if changed else "")
        return run(["make", "deploy"], cwd=repo(), env=env, check=False, timeout=2400)

    # --- конфиг инсталляции в DATA_DIR (раскладка сервиса — deploy/README.md reports) --------------------------

    def write_config(self, source_dsn: str) -> None:
        """Инсталляция режима public с пакетом `sales_public` и ключом ci; кладётся до выкатки, как владелец."""
        step("конфиг инсталляции %s (public, лимит %d/ч) в %s/config", INSTALLATION, PER_IP, self.data_dir)
        import rs_kit  # noqa: PLC0415 — набор reports-service: пакеты и область
        from report_engine_pkgs import SCOPE_T1  # noqa: PLC0415

        cfg = self.tmp / "config"
        shutil.rmtree(cfg, ignore_errors=True)
        (cfg / "installations").mkdir(parents=True)
        pkg = rs_kit.public_package()
        pkg.files["report.yaml"]["id"] = PUBLIC_REPORT
        pkg.write(cfg / "packages" / INSTALLATION / PUBLIC_REPORT)
        inst = {"id": INSTALLATION, "mode": "public", "demo": False, "origins": [], "keys": {},
                "public_scope": SCOPE_T1,
                "server_keys": {"ci": {"sha256_env": "REPORTS_KEY_CI_SHA256", "roles": ["viewer", "editor"]}},
                "sources": {"main": {"kind": "postgres", "dsn_env": "SRC_MAIN_DSN", "schemas": ["data"],
                                     "consistency": "strict", "statement_timeout_ms": 10000, "max_rows": 10000,
                                     "max_bytes": 10_000_000}},
                "packages_dir": f"/config/packages/{INSTALLATION}",
                "limits": {"runs_parallel": 2, "public_runs_per_ip_hour": PER_IP}}
        (cfg / "installations" / f"{INSTALLATION}.yaml").write_text(json.dumps(inst, ensure_ascii=False))
        (cfg / "sources.env").write_text(f"SRC_MAIN_DSN={source_dsn}\n")
        (cfg / "keys.env").write_text(f"REPORTS_KEY_CI_SHA256={hashlib.sha256(self.server_key.encode()).hexdigest()}\n")
        h = self.host
        run(["docker", "cp", str(cfg), f"{h.name}:{self.data_dir}/config"])
        h.sh(f"chown -R deploy:deploy {self.data_dir}/config && chmod -R a+rX {self.data_dir}/config "
             f"&& chmod 600 {self.data_dir}/config/sources.env {self.data_dir}/config/keys.env")

    # --- наблюдение -------------------------------------------------------------------------------------------

    def client(self, **headers) -> httpx.Client:
        assert self.ca, "тестовый сервер без входа"
        return httpx.Client(base_url=self.url, verify=ssl.create_default_context(cafile=str(self.ca)),
                            headers=headers, timeout=30)

    def local_health(self) -> dict:
        """R10 (а): `/health` на хосте, мимо входа."""
        out = self.host.sh(f"curl -fsS -m 10 http://127.0.0.1:{self.port}/health").out
        return json.loads(out)

    def edge_from_host(self, path: str, body: dict, token: str | None = None) -> dict:
        """POST ко входу с самого тестового сервера (источник 127.0.0.1) — второй клиент для A8."""
        if self.host.sh("test -f /tmp/edge-root.crt", check=False).code != 0:
            self.host.sh("docker exec edge cat /data/caddy/pki/authorities/local/root.crt > /tmp/edge-root.crt")
        auth = f"-H 'Authorization: Bearer {token}' " if token else ""
        out = self.host.sh(f"curl -sS -m 30 --cacert /tmp/edge-root.crt --resolve localhost:443:127.0.0.1 "
                           f"-o /tmp/edge-body -w '%{{http_code}}' -X POST -H 'Content-Type: application/json' {auth}"
                           f"-d '{json.dumps(body)}' https://localhost{path}; echo; cat /tmp/edge-body").out
        code, _, rest = out.partition("\n")
        return {"code": int(code), "body": rest}

    def project_containers(self) -> dict[str, dict]:
        return {k: c for k, c in self.host.inner().items()
                if c["Config"]["Labels"].get("com.docker.compose.project") == self.project}

    def all_compose_containers(self) -> dict[str, dict]:
        return self.host.inner()

    def ssh_logins(self) -> int:
        """Число входов по SSH на тестовый сервер (журнал sshd -e — вывод контейнера)."""
        return run(["docker", "logs", self.host.name], check=False).text.count("Accepted publickey")

    def remove(self) -> None:
        self.host.remove()
