"""Тестовый сервер для `make deploy`: привилегированный контейнер Docker-in-Docker с sshd и пользователем deploy.

Общий для сервисов с выкаткой по схеме шлюза (`reports-llm`, `reports`): каталог данных сервиса — `data_dir`
(`/srv/<сервис>`, по умолчанию — шлюза), имена переменных выкатки — префикс `service` в `deploy_env`.
Варианты диска данных: `ok` — отдельный том, `small` — tmpfs 10 МБ, `none` — каталога нет, `dir` — обычный каталог
(не точка монтирования), `readonly` — каталог есть, но принадлежит root (нет записи у deploy).

Площадка по контракту `neral-devops` (`contract.md`, задача service-contract): `start_edge` поднимает внутри сервера
общий вход — Caddy с внутренним CA на 443 перед `127.0.0.1:<порт сервиса>`, по гарантиям входа контракта (только
публичные пути, прочее — 404; `X-Forwarded-For` заменяется адресом клиента; потоки без буферизации).
"""

import json
import time
import uuid
from pathlib import Path

from lib.sh import run

HERE = Path(__file__).parent
IMAGE = "neral-e2e/fakehost:local"
VERSITY_IMAGE = "versity/versitygw:v1.8.0"
# образ входа — тот же, что у neral-edge и локального стенда reports; переносится с хоста по тегу (без скачивания)
EDGE_IMAGE = "caddy:2.11.7-alpine"


def short_id() -> str:
    return uuid.uuid4().hex[:8]


def image_exists() -> bool:
    return run(["docker", "image", "inspect", IMAGE], check=False).code == 0


def build_image() -> None:
    """Сборка образа тестового сервера — по команде владельца (`lib.selfcheck` или прогон с `E2E_REBUILD=1`)."""
    run(["docker", "build", "-q", "-t", IMAGE, str(HERE / "fakehost")], timeout=1800)


class FakeHost:
    def __init__(self, tmp: Path, data: str = "ok", data_dir: str = "/srv/gateway"):
        self.name = f"e2e-fakehost-{short_id()}"
        self.tmp = tmp
        self.key = tmp / f"{self.name}-key"
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key)])
        mount = {
            "ok": ["--mount", f"type=volume,src={self.name}-data,dst={data_dir}"],
            "small": ["--mount", f"type=tmpfs,dst={data_dir},tmpfs-size=10m"],
            "none": [], "dir": [], "readonly": [],
        }[data]
        self.network = f"{self.name}-net"
        run(["docker", "network", "create", self.network])
        run(["docker", "run", "-d", "--privileged", "--name", self.name, "--network", self.network,
             "-e", f"PUBKEY={self.key.with_suffix('.pub').read_text().strip()}",
             "-p", "127.0.0.1::22", "-p", "127.0.0.1::443",
             "--mount", f"type=volume,src={self.name}-docker,dst=/var/lib/docker", *mount, IMAGE])
        self._wait_docker()
        if data in ("dir", "readonly"):
            self.sh(f"mkdir -p {data_dir}")
        if data not in ("none", "readonly"):                     # образ знает только /srv/gateway — права здесь
            self.sh(f"chown deploy:deploy {data_dir}")
        self.data_dir = data_dir
        self.ssh_port = self._port(22)
        self.https_port = self._port(443)
        self.known_hosts = tmp / f"{self.name}-known_hosts"
        hostkey = self.sh("cat /etc/ssh/ssh_host_ed25519_key.pub").out.split()
        self.known_hosts.write_text(f"[127.0.0.1]:{self.ssh_port} {hostkey[0]} {hostkey[1]}\n")
        self.versity_ip = None

    def _port(self, p: int) -> int:
        out = run(["docker", "port", self.name, f"{p}/tcp"]).out.splitlines()[0]
        return int(out.rsplit(":", 1)[1])

    def _wait_docker(self, timeout: float = 120) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if run(["docker", "exec", self.name, "docker", "info"], check=False).code == 0:
                return
            time.sleep(2)
        raise AssertionError("Docker внутри тестового сервера не поднялся")

    def sh(self, cmd: str, check: bool = True):
        return run(["docker", "exec", self.name, "sh", "-c", cmd], check=check)

    def preload(self, images: list[str]) -> None:
        """Сторонние образы — с хоста, чтобы выкатка на тестовый сервер не зависела от сети."""
        for img in images:
            run(["docker", "pull", "-q", img], check=False, timeout=1800)
            save = run(["sh", "-c", f"docker save {img} | docker exec -i {self.name} docker load -q"],
                       check=False, timeout=1800)
            assert save.code == 0, f"образ {img} не загружен на тестовый сервер\n{save.describe()}"

    def start_versity(self, access: str, secret: str) -> str:
        """S3 для снимков: Versity в сети тестового сервера; адрес — по IP (внутренние контейнеры не видят DNS Docker)."""
        name = f"{self.name}-versity"
        run(["docker", "run", "-d", "--name", name, "--network", self.network,
             "-e", "ROOT_ACCESS_KEY", "-e", "ROOT_SECRET_KEY",
             "--mount", f"type=volume,src={name}-data,dst=/data",
             VERSITY_IMAGE, "--port", ":7070", "posix", "/data"],
            env={"ROOT_ACCESS_KEY": access, "ROOT_SECRET_KEY": secret})
        info = json.loads(run(["docker", "inspect", name]).out)[0]
        self.versity_ip = info["NetworkSettings"]["Networks"][self.network]["IPAddress"]
        return f"http://{self.versity_ip}:7070"

    def inner(self) -> dict[str, dict]:
        """Контейнеры внутри тестового сервера: сервис compose → inspect."""
        ids = self.sh("docker ps -aq").out.split()
        if not ids:
            return {}
        res = {}
        for c in json.loads(self.sh("docker inspect " + " ".join(ids)).out):
            svc = c["Config"]["Labels"].get("com.docker.compose.service")
            if svc:
                res[svc] = c
        return res

    def images(self) -> set[str]:
        return set(self.sh("docker images --format '{{.Repository}}:{{.Tag}}'").out.split())

    def deploy_env(self, *, domain: str = "localhost", service: str = "GATEWAY") -> dict:
        return {
            "DEPLOY_HOST": "127.0.0.1",
            "DEPLOY_PORT": str(self.ssh_port),
            "DEPLOY_USER": "deploy",
            "DEPLOY_SSH_KEY_FILE": str(self.key),
            "DEPLOY_KNOWN_HOSTS_FILE": str(self.known_hosts),
            f"{service}_DOMAIN": domain,
            f"{service}_URL": f"https://localhost:{self.https_port}",
            "TLS_MODE": "internal",
        }

    def root_ca(self) -> Path:
        """Корень CA Caddy с тестового сервера — для проверок теста по HTTPS."""
        cid = self.sh("docker ps -q --filter label=com.docker.compose.service=caddy").out.strip()
        pem = self.sh(f"docker exec {cid} cat /data/caddy/pki/authorities/local/root.crt").out
        p = self.tmp / f"{self.name}-root.crt"
        p.write_text(pem)
        return p

    # --- общий вход площадки (контракт service-contract, раздел 3.2) -----------------------------------------

    def start_edge(self, upstream_port: int, paths: list[str], domain: str = "localhost") -> None:
        """Caddy входа в сети хоста тестового сервера: 443 → `127.0.0.1:upstream_port` только для `paths`."""
        self.edge = {"port": upstream_port, "paths": paths, "domain": domain}
        if not self.sh(f"docker image inspect {EDGE_IMAGE} >/dev/null 2>&1", check=False).code == 0:
            save = run(["sh", "-c", f"docker save {EDGE_IMAGE} | docker exec -i {self.name} docker load -q"],
                       check=False, timeout=600)
            assert save.code == 0, f"образ входа {EDGE_IMAGE} не перенесён (нужен на хосте)\n{save.describe()}"
        self._write_edge(routed=True)
        self.sh(f"docker run -d --name edge --network host --restart unless-stopped "
                f"-v /etc/edge:/etc/caddy:ro -v edge-data:/data {EDGE_IMAGE}")
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.sh("docker exec edge test -f /data/caddy/pki/authorities/local/root.crt", check=False).code == 0:
                return
            time.sleep(1)
        raise AssertionError("вход тестового сервера не выпустил внутренний CA за 60 с")

    def _write_edge(self, routed: bool) -> None:
        e = self.edge
        route = (f"""	@svc path {' '.join(e['paths'])}
	handle @svc {{
		reverse_proxy 127.0.0.1:{e['port']} {{
			header_up X-Forwarded-For {{remote_host}}
			header_up X-Forwarded-Proto https
			flush_interval -1
		}}
	}}
""" if routed else "")
        conf = f"""{{
	auto_https disable_redirects
}}
{e['domain']} {{
	tls internal
{route}	handle {{
		respond 404
	}}
}}
"""
        self.sh("mkdir -p /etc/edge && cat > /etc/edge/Caddyfile <<'EOF'\n" + conf + "EOF")

    def edge_route(self, routed: bool) -> None:
        """Снять (`False`) или вернуть (`True`) маршрут сервиса во входе — без перезапуска входа."""
        self._write_edge(routed)
        self.sh("docker exec edge caddy reload --config /etc/caddy/Caddyfile")

    def edge_ca(self) -> Path:
        """Корень внутреннего CA входа — для клиента теста и для дымовой проверки выкатки через SERVICE_URL."""
        pem = self.sh("docker exec edge cat /data/caddy/pki/authorities/local/root.crt").out
        p = self.tmp / f"{self.name}-edge-root.crt"
        p.write_text(pem)
        return p

    def remove(self) -> None:
        for args in (["rm", "-f", "-v", self.name], ["rm", "-f", "-v", f"{self.name}-versity"],
                     ["network", "rm", self.network],
                     ["volume", "rm", "-f", f"{self.name}-data", f"{self.name}-docker", f"{self.name}-versity-data"]):
            run(["docker", *args], check=False)
