"""Демосценарий: манифест scenarios/<id>/scenario.yaml, имена схем, конфиг модели."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

REPO = Path(os.environ.get("NERAL_REPO", Path(__file__).resolve().parents[2]))
SCENARIOS = REPO / "scenarios"
ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
RESERVED = {"api", "assets", "health", "scenarios", "platform", "public"}  # заняты маршрутами web и схемами


@dataclass(frozen=True)
class Scenario:
    id: str
    slug: str
    title: str
    version: str
    dir: Path
    manifest: dict

    # Схемы сценария выводятся из id: сценарий не выбирает их сам и не может задеть чужие
    @property
    def schemas(self) -> dict[str, str]:
        return {"schema": f"{self.id}_raw", "staging_schema": f"{self.id}_raw_staging",
                "mart_schema": f"{self.id}_mart", "mart_staging_schema": f"{self.id}_mart_staging"}

    @property
    def module(self) -> str:
        return f"scenarios.{self.id}.generator"

    def config(self) -> dict:
        """config.yaml сценария + секция db с именами схем."""
        cfg = yaml.safe_load((self.dir / "config.yaml").read_text())
        cfg["db"] = self.schemas
        return cfg

    def sql_files(self, part: str) -> list[Path]:
        """SQL-часть манифеста (marts, functions): файлы по порядку исполнения, пути от каталога сценария."""
        files = [self.dir / f for f in self.manifest.get(part) or []]
        missing = [str(f.relative_to(self.dir)) for f in files if not f.is_file()]
        if missing:
            raise FileNotFoundError(f"scenario.yaml → {part}: нет файлов {missing}")
        return files


def load(scenario_id: str) -> Scenario:
    if not ID_RE.match(scenario_id) or scenario_id in RESERVED:
        raise ValueError(f"Недопустимый id сценария: {scenario_id!r} (a-z, 0-9, _; начинается с буквы; не из {sorted(RESERVED)})")
    d = SCENARIOS / scenario_id
    if not (d / "scenario.yaml").exists():
        raise FileNotFoundError(f"Нет сценария {scenario_id}: ожидается {d / 'scenario.yaml'}")
    m = yaml.safe_load((d / "scenario.yaml").read_text())
    if m.get("id") != scenario_id:
        raise ValueError(f"{d / 'scenario.yaml'}: id {m.get('id')!r} не совпадает с каталогом {scenario_id!r}")
    slug = m.get("slug", scenario_id.replace("_", "-"))
    if not SLUG_RE.match(slug) or slug in RESERVED:
        raise ValueError(f"{d / 'scenario.yaml'}: недопустимый slug {slug!r} (a-z, 0-9, -; не из {sorted(RESERVED)})")
    return Scenario(id=scenario_id, slug=slug, title=m["title"], version=str(m.get("version", "0.0.0")), dir=d, manifest=m)


def of_file(path: str | Path) -> Scenario:
    """Сценарий, которому принадлежит файл (для модулей генератора: of_file(__file__))."""
    p = Path(path).resolve()
    rel = p.relative_to(SCENARIOS.resolve())
    return load(rel.parts[0])


def available() -> list[str]:
    return sorted(p.parent.name for p in SCENARIOS.glob("*/scenario.yaml") if not p.parent.name.startswith("_"))
