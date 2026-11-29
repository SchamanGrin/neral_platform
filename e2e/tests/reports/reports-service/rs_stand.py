"""Локальный стенд `reports` в Docker как чёрный ящик: `make up / down / build` репозитория, контейнеры, HTTPS Caddy.

Имена переменных — контракт стенда спеки `reports-service` (раздел 3, «Стенд compose»). Модель — заглушка на адресе
моста Docker (`host.docker.internal`), источник — Postgres теста, подключённый к сети стенда.
Сборка образа (`make build`) — только по команде владельца: тег — `REPORTS_TAG` из окружения прогона.
"""

import json
import os
import shutil
import ssl
import subprocess
import time
import uuid
from pathlib import Path

import httpx

COMPOSE_FILES = ["-f", "compose.yaml", "-f", "compose.local.yaml"]


def sh(cmd: list[str], cwd: Path | None = None, env: dict | None = None, check: bool = True,
       timeout: float = 900) -> subprocess.CompletedProcess:
    r = subprocess.run([str(c) for c in cmd], cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True,
                       text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise AssertionError(f"$ {' '.join(map(str, cmd))}\nкод {r.returncode}\n{(r.stdout + r.stderr)[-3000:]}")
    return r


def bridge_ip() -> str:
    """Адрес машины в сети Docker по умолчанию — туда смотрит `host.docker.internal` (host-gateway)."""
    out = sh(["docker", "network", "inspect", "bridge"]).stdout
    return json.loads(out)[0]["IPAM"]["Config"][0]["Gateway"]


def reports_tag() -> str:
    tag = os.environ.get("REPORTS_TAG")
    if not tag:
        raise AssertionError("не задан REPORTS_TAG: образ стенда собирает владелец (`make build` в neral-reports)")
    have = subprocess.run(["docker", "image", "inspect", f"neral-reports/service:{tag}"], capture_output=True)
    if have.returncode != 0:
        raise AssertionError(f"нет образа neral-reports/service:{tag}: сборка — по команде владельца")
    return tag


def free_port() -> int:
    from lib import ports
    return ports.free_port()                     # диапазон воркера xdist, не bind(0) (stand-speed R13)


class Stand:
    def __init__(self, repo: Path, tmp: Path, svc_cfg, llm_url: str, sources_env: dict[str, str]):
        self.repo = repo
        self.tmp = tmp
        self.project = "e2e-rs-" + uuid.uuid4().hex[:8]
        self.tag = reports_tag()
        self.https_port, self.http_port = free_port(), free_port()
        self.config = tmp / "stand-config"
        shutil.copytree(svc_cfg.config_dir, self.config)
        inst = svc_cfg.installation | {"packages_dir": f"/config/packages/{svc_cfg.installation['id']}"}
        (self.config / "installations" / f"{inst['id']}.yaml").write_text(json.dumps(inst, ensure_ascii=False))
        self.sources_env = tmp / "sources.env"
        self.sources_env.write_text("".join(f"{k}={v}\n" for k, v in sources_env.items()))
        self.secrets = {"PGPASSWORD": uuid.uuid4().hex, "LLM_API_KEY": svc_cfg.llm_key}
        self.env = {
            "COMPOSE_PROJECT_NAME": self.project, "REPORTS_TAG": self.tag,
            "REPORTS_HTTPS_PORT": str(self.https_port), "REPORTS_HTTP_PORT": str(self.http_port),
            "REPORTS_CONFIG_PATH": str(self.config), "REPORTS_SOURCES_ENV": str(self.sources_env),
            "LLM_BASE_URL": llm_url, "REPORTS_KEY_CI_SHA256": svc_cfg.env()["REPORTS_KEY_CI_SHA256"],
            **self.secrets,
        }
        self._ca: Path | None = None

    def make(self, target: str, check: bool = True, timeout: float = 900):
        return sh(["make", target], cwd=self.repo, env=self.env, check=check, timeout=timeout)

    def compose(self, *args: str, check: bool = True):
        return sh(["docker", "compose", *COMPOSE_FILES, *args], cwd=self.repo, env=self.env, check=check)

    def containers(self) -> dict[str, dict]:
        ids = sh(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}"]).stdout.split()
        if not ids:
            return {}
        return {c["Config"]["Labels"]["com.docker.compose.service"]: c
                for c in json.loads(sh(["docker", "inspect", *ids]).stdout)}

    def network(self) -> str:
        nets = sh(["docker", "network", "ls", "--format", "{{.Name}}", "--filter",
                   f"label=com.docker.compose.project={self.project}"]).stdout.split()
        assert nets, f"сеть стенда {self.project} не найдена"
        return nets[0]

    def wait_healthy(self, timeout: float = 240) -> dict[str, str]:
        end = time.monotonic() + timeout
        last: dict[str, str] = {}
        while time.monotonic() < end:
            last = {n: (c["State"].get("Health") or {}).get("Status") or c["State"]["Status"]
                    for n, c in self.containers().items()}
            if last and all(v in ("healthy", "exited") for v in last.values()):
                return last
            time.sleep(2)
        raise AssertionError(f"сервисы стенда не стали healthy за {timeout} с: {last}")

    @property
    def url(self) -> str:
        return f"https://localhost:{self.https_port}"

    def client(self, **headers) -> httpx.Client:
        if self._ca is None:
            pem = self.compose("exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt").stdout
            assert "BEGIN CERTIFICATE" in pem, "корень внутреннего CA Caddy не получен"
            self._ca = self.tmp / f"{self.project}-root.crt"
            self._ca.write_text(pem)
        return httpx.Client(base_url=self.url, verify=ssl.create_default_context(cafile=str(self._ca)),
                            headers=headers, timeout=30)

    def clean(self) -> None:
        self.compose("down", "-v", "--remove-orphans", check=False)
