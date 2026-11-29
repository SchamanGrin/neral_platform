"""Конфиг инсталляций (R3) и окружение сервиса (раздел 3 спеки).

Инсталляция — файл `<REPORTS_CONFIG_DIR>/<id>.yaml`; ключи и пароли в файле — только именами переменных окружения.
Файлы читаются при каждом обращении (дёшево): правка конфига действует без перезапуска процессов.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from neral_reports.yamlio import LoadError, load

ROLES = ("viewer", "editor", "debugger")


class ConfigError(Exception):
    pass


@dataclass
class Installation:
    id: str
    mode: str = "signed"
    demo: bool = False
    origins: list = field(default_factory=list)
    keys: dict = field(default_factory=dict)            # kid → {ed25519_public: base64}
    server_keys: dict = field(default_factory=dict)     # имя → {sha256_env, roles}
    sources: dict = field(default_factory=dict)         # имя → конфиг источника (формат --source механизма)
    packages_dir: str = ""
    limits: dict = field(default_factory=dict)
    public_scope: dict = field(default_factory=dict)    # область данных анонимов режима public (R16)
    authors: dict = field(default_factory=dict)         # автор → {rights, reports, sources, scope, keys} (author-workspace R6)
    drafts_ttl_days: float = 30                         # срок черновиков автора (R16)
    drafts_cleanup_interval_s: float = 3600             # период уборки черновиков (R16)

    @property
    def tool_timeout_s(self) -> float:
        return float(self.limits.get("tool_timeout_s") or 60)

    def limit(self, name: str, default=None):
        """Предел `limits.<name>` (R33, R34, R29); не задан — `default` (по умолчанию — без предела)."""
        v = (self.limits or {}).get(name)
        return default if v is None else v


def config_dir() -> Path:
    d = os.environ.get("REPORTS_CONFIG_DIR")
    if not d:
        raise ConfigError("не задан REPORTS_CONFIG_DIR — каталог файлов инсталляций")
    p = Path(d)
    # REPORTS_CONFIG_DIR — каталог installations/ или его родитель (каталог конфига с installations/ и packages/)
    return p / "installations" if (p / "installations").is_dir() else p


def _path(inst_id: str) -> Path | None:
    if not inst_id or "/" in inst_id or inst_id.startswith("."):
        return None
    d = config_dir()
    for name in (f"{inst_id}.yaml", f"{inst_id}.yml"):
        if (d / name).is_file():
            return d / name
    return None


def installation(inst_id: str) -> Installation | None:
    p = _path(inst_id)
    if p is None:
        return None
    try:
        data = load(p) or {}
    except (LoadError, OSError) as e:
        raise ConfigError(f"конфиг инсталляции {p.name} не читается: {e}") from None
    if data.get("id") != inst_id:
        raise ConfigError(f"конфиг {p.name}: id {data.get('id')!r} не совпадает с именем файла")
    if data.get("mode", "signed") not in ("signed", "public"):
        raise ConfigError(f"конфиг {p.name}: mode — signed или public")
    known = {k: data[k] for k in Installation.__dataclass_fields__ if k in data}
    return Installation(**known)


def installations() -> list[Installation]:
    out = []
    for p in sorted(config_dir().glob("*.y*ml")):
        inst = installation(p.stem)
        if inst:
            out.append(inst)
    return out


def env_int(name: str, default: int) -> int:
    v = os.environ.get(name)
    return int(v) if v else default


def env_float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return float(v) if v else default
