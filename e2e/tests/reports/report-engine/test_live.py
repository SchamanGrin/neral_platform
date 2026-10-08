"""Дымовой живой прогон против настоящей модели (A16). Платный: только по команде владельца, `E2E_LIVE=1`.

Ключ — `LLM_API_KEY` из окружения или из `$REPORTS_REPO/.env`; модель и провайдер — `E2E_LIVE_MODEL`,
`E2E_LIVE_PROVIDER` (модель с tool calling и strict-схемой при `require_parameters`). Адрес — `LLM_BASE_URL`
из окружения или `.env`, иначе адрес по умолчанию механизма.
"""

import os
from pathlib import Path

import pytest

from lib.sh_mask import mask_text
from report_engine_kit import load, trace_of
from report_engine_pkgs import sales_package

pytestmark = [pytest.mark.local, pytest.mark.live]


def _dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, val = line.split("=", 1)
            out[k.strip()] = val.strip()
    return out


@pytest.mark.skipif(os.environ.get("E2E_LIVE") != "1", reason="платный прогон — только по команде владельца (E2E_LIVE=1)")
def test_T16_live_model_run(runner):
    """A16: синтетический пакет против настоящей модели → код 0, проверки пройдены, стоимость в трейсе."""
    repo = Path(os.environ.get("REPORTS_REPO", "."))
    conf = {**_dotenv(repo / ".env"), **{k: v for k, v in os.environ.items() if k.startswith("LLM_")}}
    key, model, provider = conf.get("LLM_API_KEY"), os.environ.get("E2E_LIVE_MODEL"), os.environ.get("E2E_LIVE_PROVIDER")
    if not (key and model and provider):
        pytest.fail("нужны LLM_API_KEY (окружение или $REPORTS_REPO/.env), E2E_LIVE_MODEL, E2E_LIVE_PROVIDER",
                    pytrace=False)
    p = sales_package().copy()
    p.files["report.yaml"]["model"]["id"] = model
    p.files["report.yaml"]["model"]["provider"]["order"] = [provider]
    p.files["report.yaml"]["model"].pop("seed", None)   # необязателен (R22); многие ZDR-провайдеры его не принимают
    runner.key = key
    runner.stub = None
    env = runner.env(LLM_TIMEOUT_S=conf.get("LLM_TIMEOUT_S", "180"), LLM_BASE_URL=conf.get("LLM_BASE_URL"))
    r = runner.run(runner.package(p), env=env, timeout=900)
    assert r.code == 0, mask_text(r.describe(), key)
    trace = trace_of(r)
    calls = [c for s in trace["steps"] for c in s.get("llm_calls", [])]
    assert calls and all(c.get("cost") is not None for c in calls if c.get("status", 200) == 200), calls
    assert load(r.outdir / "document.json")["status"] == "generated"
    leaks = [x.name for x in r.outdir.iterdir() if key in x.read_bytes().decode("utf-8", "replace")]
    assert not leaks, f"ключ в артефактах: {leaks}"
