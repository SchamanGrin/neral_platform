"""Облако A2 глазами теста: только чтение API тестового проекта (ВМ, сети, группы, квоты).

Данные окружения — `inventory.env` тестового проекта (`A2_TEST_INVENTORY`, по умолчанию
`$DEVOPS_REPO/servers/a2-test/inventory.env`): `KEYS_DIR`, `A2_API_ENV_FILE`, `A2_API_KEY_VAR`, `A2_PROJECT_ID`.
Ключ читается программой, регистрируется как секрет (`lib.sh.mask`) и не выводится.
"""

import os
from pathlib import Path

import httpx

from lib.sh import register_secret

API = os.environ.get("A2_API_URL", "https://my-api.a2-cloud.ru/api/v1")


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE построчно, без интерпретации shell (в значениях бывает `|`)."""
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def inventory_path() -> Path:
    v = os.environ.get("A2_TEST_INVENTORY")
    if v:
        return Path(v)
    devops = os.environ.get("DEVOPS_REPO")
    if not devops:
        raise AssertionError("не задано DEVOPS_REPO (или A2_TEST_INVENTORY): нужен inventory.env тестового проекта A2")
    return Path(devops) / "servers" / "a2-test" / "inventory.env"


class A2:
    def __init__(self, inventory: Path | None = None):
        inv_path = inventory or inventory_path()
        if not inv_path.exists():
            raise AssertionError(f"нет {inv_path}: данные окружения тестового проекта A2 (шаблон — inventory.env.example)")
        self.inv = read_env_file(inv_path)
        for k in ("KEYS_DIR", "A2_API_ENV_FILE", "A2_API_KEY_VAR", "A2_PROJECT_ID"):
            if not self.inv.get(k):
                raise AssertionError(f"в {inv_path} не задано {k}")
        keys = read_env_file(Path(self.inv["KEYS_DIR"]) / self.inv["A2_API_ENV_FILE"])
        self.key = keys.get(self.inv["A2_API_KEY_VAR"], "")
        if not self.key:
            raise AssertionError(f"в файле ключей нет {self.inv['A2_API_KEY_VAR']}")
        register_secret(self.key)
        self.project = str(self.inv["A2_PROJECT_ID"])
        self.http = httpx.Client(base_url=API, timeout=30,
                                 headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json"})

    def get(self, path: str, **params):
        r = self.http.get(path, params=params or None)
        if r.status_code != 200:
            raise AssertionError(f"A2 API GET {path}: {r.status_code}")
        body = r.json()
        return body.get("data", body) if isinstance(body, dict) else body

    def servers(self) -> list[dict]:
        return [s for s in self.get("/servers") if str(s.get("project_id")) == self.project]

    def networks(self) -> list[dict]:
        return self.get("/networks", project_id=self.project)

    def security_groups(self) -> list[dict]:
        return [g for g in self.get("/security-groups", project_id=self.project)
                if str(g.get("project_id")) == self.project]

    def security_group(self, gid) -> dict:
        return self.get(f"/security-groups/{gid}")

    def floating_ips_used(self) -> int:
        return int(self.get("/tenant/quota")["network"]["floating_ips"]["used"])
