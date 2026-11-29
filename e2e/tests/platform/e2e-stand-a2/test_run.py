"""T2–T4 (A2, A3, A7): полный прогон задачи service-contract на временной ВМ — один прогон на модуль.

Ветки — `main` всех репозиториев (service-contract влита, зелёная на ручном стенде). Итоги — во временном каталоге
теста; T3 и T4 читают итоги и наблюдения T2.
"""

import hashlib
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from lib.sh import step
from st_kit import StandRun, Watch, repos_env, stand_log_steps, vm_prefix

TASK = "service-contract"

pytestmark = pytest.mark.cloud

FILES = ("stand.log", "task.log", "task.xml", "regression.log", "regression.xml", "check.log", "codes", "shas", "vm")


def _known_hosts_digest() -> str:
    p = Path.home() / ".ssh" / "known_hosts"
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "нет файла"


@pytest.fixture(scope="module")
def full_run(stand, a2, tmp_path_factory):
    """Один полный прогон: код, вывод, итоги, ВМ, увиденные в облаке, и сверка облака после."""
    assert not a2.servers(), "в тестовом проекте уже есть ВМ — `stand.sh reap` или чужой прогон (T2 сверяет адреса)"
    ips_before = a2.floating_ips_used()
    kh_before = _known_hosts_digest()
    out = tmp_path_factory.mktemp("full-run")
    step("полный прогон service-contract на временной ВМ → %s", out)
    with Watch(a2) as watch:
        r = StandRun(stand, ["run", "--task", TASK, "--repo", "reports=main", "--repo", "devops=main",
                             "--tests", "main", "--task-tests", "tests/reports/service-contract",
                             "--regression", "reports", "--out", str(out)], out, env=repos_env())
        code = r.wait(timeout=3 * 3600)
    return {"code": code, "text": r.text, "out": out, "watch": watch, "ips_before": ips_before,
            "kh_before": kh_before, "a2": a2}


def _junit(path: Path) -> dict:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    tot = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for s in suites:
        for k in tot:
            tot[k] += int(s.get(k, 0))
    tot["passed"] = tot["tests"] - tot["failures"] - tot["errors"] - tot["skipped"]
    return tot


def test_T2_full_run_green(full_run):
    out = full_run["out"]
    assert full_run["code"] == 0, f"код прогона {full_run['code']}, ожидался 0; итоги — {out}"

    missing = [f for f in FILES if not (out / f).exists()]
    assert not missing, f"нет итогов: {missing}"

    task = _junit(out / "task.xml")
    assert task["passed"] == 15 and task["failures"] == 0 and task["errors"] == 0, f"тесты задачи: {task}"
    reg = _junit(out / "regression.xml")
    assert reg["failures"] == 0 and reg["errors"] == 0 and reg["passed"] > 0, f"регрессия: {reg}"

    codes = dict(line.split("=", 1) for line in (out / "codes").read_text().split() if "=" in line)
    assert codes.get("check") == "0", f"make check: {codes}"

    step("SHA в итогах — те же, что у локальных веток")
    env = repos_env()
    paths = {"reports": env["REPORTS_REPO"], "devops": env["DEVOPS_REPO"], "demo": env["DEMO_REPO"],
             "e2e": env["E2E_REPO"]}
    shas = {}
    for line in (out / "shas").read_text().splitlines():
        repo, branch, sha = line.split()
        shas[(repo, branch)] = sha
        assert len(sha) == 40, f"не полный SHA: {line}"
    # все доставленные ветки: проект задачи, devops, demo (нужны тестам), e2e — ветка тестов (здесь main) и main
    for repo, branch in (("reports", "main"), ("devops", "main"), ("demo", "main"), ("e2e", "main")):
        assert (repo, branch) in shas, f"в shas нет {repo} {branch}"
        local = subprocess.run(["git", "-C", paths[repo], "rev-parse", branch], capture_output=True, text=True).stdout.strip()
        assert shas[(repo, branch)] == local, f"{repo} {branch}: в итогах {shas[(repo, branch)]}, локально {local}"

    step("облако после прогона: ВМ нет, адресов — как до")
    a2 = full_run["a2"]
    assert full_run["watch"].seen, "во время прогона ВМ в проекте не появлялась — прогон шёл не на временной ВМ?"
    assert full_run["watch"].max_together == 1, "во время прогона в проекте была чужая ВМ — сверка адресов неточна"
    left = [s["name"] for s in a2.servers() if str(s.get("name", "")).startswith(vm_prefix(TASK))]
    assert not left, f"после прогона в проекте осталась ВМ {left} — `stand.sh reap`"
    assert a2.floating_ips_used() == full_run["ips_before"], "публичных адресов больше, чем до прогона"


def test_T3_sets_parallel_after_build(full_run):
    steps = stand_log_steps(full_run["out"])
    t = {}
    for when, name, event, _ in steps:
        t.setdefault(name, {})[event] = when          # ISO 8601 в одном поясе сравнимо строкой
    for name in ("build", "pull", "task", "regression", "check"):
        assert {"start", "end"} <= set(t.get(name, {})), f"в stand.log нет start/end шага {name}"
    ready = max(t["build"]["end"], t["pull"]["end"])
    sets = ("task", "regression", "check")
    for s in sets:
        assert t[s]["start"] >= ready, f"{s} стартовал ({t[s]['start']}) до конца сборки и pull ({ready})"
    for i, a in enumerate(sets):
        for b in sets[i + 1:]:
            assert t[a]["start"] < t[b]["end"] and t[b]["start"] < t[a]["end"], \
                f"{a} и {b} шли не одновременно: {t[a]} / {t[b]}"


def test_T4_no_secrets_ips_ids(full_run):
    a2, out = full_run["a2"], full_run["out"]
    leaks = full_run["watch"].leaks()
    forbidden = {"значение ключа API": [a2.key], "id проекта": [a2.project] if len(a2.project) >= 3 else [],
                 "id или адрес ВМ": leaks}
    texts = {"вывод команды": full_run["text"]}
    for p in out.rglob("*"):
        if p.is_file():
            texts[str(p.relative_to(out))] = p.read_text(encoding="utf-8", errors="replace")
    found = []
    for what, values in forbidden.items():
        for v in values:
            for where, text in texts.items():
                if v and v in text:
                    found.append(f"{what} — в {where}")
    assert not found, "в выводе и итогах — данные окружения:\n" + "\n".join(sorted(set(found)))
    assert _known_hosts_digest() == full_run["kh_before"], "~/.ssh/known_hosts разработчика изменился"
