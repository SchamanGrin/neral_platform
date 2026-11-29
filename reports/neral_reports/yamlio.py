"""Чтение YAML / JSON частей пакета: только безопасная загрузка, понятная ошибка с местом."""

import json
import re
from pathlib import Path

import yaml


class _Loader(yaml.SafeLoader):
    """SafeLoader с числами по YAML 1.2: `1e-09` — число (в YAML 1.1 без точки — строка)."""


_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"""^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+]?[0-9]+)?
                |[-+]?(?:[0-9][0-9_]*)(?:[eE][-+]?[0-9]+)
                |\.[0-9_]+(?:[eE][-+][0-9]+)?
                |[-+]?\.(?:inf|Inf|INF)
                |\.(?:nan|NaN|NAN))$""", re.X),
    list("-+0123456789."))


class LoadError(Exception):
    def __init__(self, file: Path, message: str):
        super().__init__(message)
        self.file = file
        self.message = message


def load(path: Path):
    text = path.read_text(encoding="utf-8")
    try:
        if path.suffix == ".json":
            return json.loads(text)
        return yaml.load(text, Loader=_Loader)  # noqa: S506 — SafeLoader с исправленным резолвером чисел
    except (yaml.YAMLError, json.JSONDecodeError) as e:
        raise LoadError(path, f"файл не читается как {'JSON' if path.suffix == '.json' else 'YAML'}: {e}") from None


def dump_yaml(data) -> str:
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=110)
