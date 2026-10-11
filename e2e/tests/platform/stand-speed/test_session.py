"""T1–T11 (A1–A4, A8–A11, A13): сессия отладки на одной ВМ — один `up` на модуль, круги `test` по порядку, `down`.

Проект сессии — `reports`: клон `main` во временном каталоге с веткой `ss-probe`, в которую тесты добавляют коммиты
(`REPORTS_REPO` — клон). Вместо тестов задачи круги гоняют пробники `probes/` из ветки тестов этой задачи. Тесты
модуля идут по порядку и опираются на ВМ сессии и итоги предыдущих; без `up` (T1) остальные падают.
Рядом с сессией живёт чужая ВМ проекта (A8): её 10 мин набегают, пока идут `up` и круги.
"""

import re
import signal
import time
from pathlib import Path

import pytest

from lib.sh import step
from ss_kit import (TESTS_BRANCH, ForeignVM, Stand, bundles, clone, codes, commit, git, guarded, iso_s, junit_cases,
                    known_hosts_digest, probe, session_dir, session_lines, session_vms, shas, step_times, steps)
from st_kit import repos_env

TASK = "stand-speed-sess"
BRANCH = "ss-probe"
CODE_FILE = "neral_reports_service/__init__.py"       # правка кода проекта: файл образа сервиса

pytestmark = pytest.mark.cloud


@pytest.fixture(scope="module")
def sess(stand, a2, tmp_path_factory):
    """Чужая ВМ и `up` сессии; после модуля — `down`, если ВМ сессии осталась, удаление чужой ВМ, сверка облака."""
    base = tmp_path_factory.mktemp("session")
    repo = clone(repos_env()["REPORTS_REPO"], base / "reports", BRANCH)
    st = Stand(stand, TASK, env={"REPORTS_REPO": str(repo)})
    ctx = {"base": base, "repo": repo, "st": st, "a2": a2, "kh": known_hosts_digest(), "n": 0}
    foreign = ctx["foreign"] = ForeignVM(a2, base / "foreign-state")
    with guarded(a2) as g:
        g.own(TASK)
        ctx["guard"] = g
        try:
            step("чужая ВМ %s — до up", foreign.name)
            foreign.create()
            out = base / "up"
            step("up сессии %s: reports=%s → %s", TASK, BRANCH, out)
            code, text, secs = st.call("up", out, "--repo", f"reports={BRANCH}", "--tests", TESTS_BRANCH,
                                       timeout=3600)
            ctx["up"] = {"code": code, "text": text, "out": out, "secs": secs}
            yield ctx
        finally:
            if session_vms(a2, TASK):
                step("после модуля ВМ сессии жива — down")
                st.call("down", None, timeout=900)
            foreign.delete()


def circle(sess, *args: str, timeout: float = 3600) -> dict:
    """Круг `test` сессии: код, вывод, итоги, секунды от запуска до кода."""
    sess["n"] += 1
    out = sess["base"] / f"circle-{sess['n']}"
    step("круг %d: test %s", sess["n"], " ".join(args))
    code, text, secs = sess["st"].call("test", out, *args, timeout=timeout)
    return {"code": code, "text": text, "out": out, "secs": secs}


def vm_name(sess) -> str:
    vms = session_vms(sess["a2"], TASK)
    assert len(vms) == 1, f"ВМ сессии в облаке: {[v.get('name') for v in vms]}, ожидалась одна"
    return str(vms[0]["name"])


def test_T1_up_prepares_session(sess):
    up = sess["up"]
    assert up["code"] == 0, f"up: код {up['code']}, ожидался 0; итоги — {up['out']}"
    t = step_times(up["out"])
    for name in ("vm", "ready", "code", "prepare", "build", "pull"):
        assert t.get(name, {}).get("code") == "0", f"up: шаг {name} не завершился кодом 0: {t.get(name)}"
    ran = {n for _, n, _, _ in steps(up["out"])} & {"task", "regression", "check", "exclusive"}
    assert not ran, f"up гонял тесты: шаги {sorted(ran)}"
    name = vm_name(sess)

    step("status: сессия с остатком простоя и срока")
    st = sess["st"].plain("status", timeout=120)
    line = next((ln for ln in st.text.splitlines() if name in ln), "")
    assert line, f"status не показывает ВМ сессии {name}:\n{st.text[-2000:]}"
    idle = re.search(r"простой\D*(\d+)\s*мин", line)
    ttl = re.search(r"срок\D*(\d+)\s*мин", line)
    assert idle and 0 < int(idle.group(1)) <= 60, f"status: нет остатка простоя ≤ 60 мин: {line!r}"
    assert ttl and 60 < int(ttl.group(1)) <= 480, f"status: нет остатка срока ≤ 8 ч: {line!r}"

    step("каталог сессии: права 700, known_hosts хеширован")
    d = session_dir(TASK)
    assert d.is_dir(), f"нет каталога сессии {d}"
    assert d.stat().st_mode & 0o777 == 0o700, f"права каталога сессии {oct(d.stat().st_mode & 0o777)}, ожидались 700"
    kh = d / "known_hosts"
    assert kh.exists(), f"нет {kh}"
    lines = [ln for ln in kh.read_text().splitlines() if ln.strip()]
    assert lines and all(ln.startswith("|1|") for ln in lines), "known_hosts сессии не хеширован (HashKnownHosts)"
    # адреса и id ВМ в каталоге сессии — T10 (A13)


def test_T2_session_conflicts_exit2(sess):
    """A9 (R1): второй `up` при живой сессии и `test`/`down` без сессии — код 2, новых ВМ нет."""
    st = sess["st"]
    code, text, _ = st.call("up", sess["base"] / "up-again", "--repo", f"reports={BRANCH}", "--tests", TESTS_BRANCH,
                            timeout=600)
    assert code == 2, f"up при живой сессии: код {code}, ожидался 2"
    assert "сессия есть" in text, "up при живой сессии не называет причину («сессия есть: test или down»)"
    assert len(session_vms(sess["a2"], TASK)) == 1, "второй up создал ВМ"

    none = Stand(st.stand, "stand-speed-nosess", env=st.env)
    for cmd in ("test", "down"):
        code, text, _ = none.call(cmd, None, timeout=300)
        st.texts.append(text)
        assert code == 2, f"{cmd} без сессии: код {code}, ожидался 2"
        assert "сессии нет" in text, f"{cmd} без сессии не называет причину («сессии нет — up»)"


def test_T3_incremental_circle(sess):
    """A2 (R3, R4, R6): новый коммит → инкремент и сборка; круг без коммитов — сборка и доставка пропущены."""
    repo = sess["repo"]
    old = git(repo, "rev-parse", "HEAD")
    new = commit(repo, CODE_FILE, "# stand-speed: круг 1")
    name = vm_name(sess)

    c1 = circle(sess, *probe("probe_minute.py"))
    assert c1["code"] == 0, f"круг с коммитом: код {c1['code']}, ожидался 0; итоги — {c1['out']}"
    inc = bundles(c1["out"], "reports")
    assert inc == [f"{old}..{new}"], f"доставка reports: {inc}, ожидался инкремент {old[:12]}..{new[:12]}"
    t = step_times(c1["out"])
    assert t.get("build", {}).get("code") == "0" and "skip" not in t.get("build", {}), \
        f"сборка после правки кода не выполнена: {t.get('build')}"
    assert shas(c1["out"]).get(("reports", BRANCH)) == new, "shas: SHA reports — не новая голова ветки"
    assert set(codes(c1["out"])) == {"task"}, f"круг по умолчанию — только тесты задачи (R6): {codes(c1['out'])}"
    s1 = session_lines(c1["out"])
    assert len(s1) == 1 and s1[0][0] == name, f"строка session круга: {s1}, ВМ сессии {name}"

    c2 = circle(sess, *probe("probe_ok.py"))
    assert c2["code"] == 0, f"круг без коммитов: код {c2['code']}, итоги — {c2['out']}"
    t = step_times(c2["out"])
    assert "skip" in t.get("build", {}), f"круг без коммитов пересобрал проект: {t.get('build')}"
    assert not [b for b in bundles(c2["out"], "reports") if ".." in b or b.startswith("full")], \
        f"круг без коммитов вёз бандл reports: {bundles(c2['out'], 'reports')}"
    s2 = session_lines(c2["out"])
    assert len(s2) == 1 and s2[0][0] == name and s2[0][1] == s1[0][1] + 1, f"строки session: {s1} → {s2}"
    assert len({str(s.get('name')) for s in sess["guard"].watch.seen.values() if sess['guard'].mine(s)}) == 1, \
        "за круги в облаке была другая ВМ задачи"


def test_T4_rewritten_branch_full_bundle(sess):
    """A3 (R3): история ветки переписана — полный бандл, круг проходит."""
    repo = sess["repo"]
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    new = commit(repo, CODE_FILE, "# stand-speed: круг после переписи")
    c = circle(sess, *probe("probe_ok.py"))
    assert c["code"] == 0, f"круг после переписи: код {c['code']}, итоги — {c['out']}"
    assert bundles(c["out"], "reports") == [f"full {new}"], \
        f"доставка reports после переписи: {bundles(c['out'], 'reports')}, ожидался полный бандл {new[:12]}"
    assert shas(c["out"]).get(("reports", BRANCH)) == new, "shas: SHA reports — не новая голова ветки"


def test_T5_circle_cleans_to_base(sess):
    """A4 (R5): остатки круга 1 убраны до тестов круга 2; база и кэш сборки целы; кэш ограничен `builder.gc`."""
    c1 = circle(sess, *probe("probe_leftover.py"))
    assert c1["code"] == 0, f"круг с остатками: код {c1['code']}, итоги — {c1['out']}"
    c2 = circle(sess, *probe("probe_clean.py"))
    assert c2["code"] == 0, f"пробник чистоты красный (код {c2['code']}): см. {c2['out']}/task.log"
    t = step_times(c2["out"])
    assert t.get("clean", {}).get("code") == "0", f"нет шага clean с кодом 0: {t.get('clean')}"
    assert t["clean"]["end"] <= t.get("task", {}).get("start", ""), "clean закончился позже старта тестов"


def test_T6_parallel_by_module(sess):
    """A10 (R11, R14): 4 модуля × 2 теста по 30 с, `--workers 4` — набор < 2 мин, модуль — на одном воркере."""
    c = circle(sess, "--workers", "4", *probe("par"))
    out = c["out"]
    assert c["code"] == 0, f"круг: код {c['code']}, итоги — {out}"
    t = step_times(out)["task"]
    secs = iso_s(t["end"]) - iso_s(t["start"])
    assert secs < 120, f"набор task — {secs:.0f} с, ожидалось < 120 (последовательно — 240)"
    cases = junit_cases(out / "task.xml")
    assert len(cases) == 8 and all(x["outcome"] == "passed" for x in cases), \
        f"task.xml: {[(x['id'], x['outcome']) for x in cases]}"
    by_mod: dict[str, set] = {}
    for x in cases:
        by_mod.setdefault(x["props"].get("module"), set()).add(x["props"].get("worker"))
    assert all(len(w) == 1 for w in by_mod.values()), f"тесты модуля на разных воркерах: {by_mod}"
    assert len(set().union(*by_mod.values()) - {"none"}) >= 2, f"набор шёл не на воркерах xdist: {by_mod}"

    step("логи воркеров и поток прогона")
    logs = sorted((out / "logs").glob("task-gw*.log"))
    assert len(logs) >= 2, f"логи воркеров logs/task-gw*.log: {[p.name for p in logs]}"
    assert all("пробник m" in p.read_text(encoding="utf-8") for p in logs), "в логах воркеров нет шагов пробника"
    assert re.search(r"\[task/gw\d+\].*пробник m", c["text"]), "в потоке прогона нет шагов с префиксом [task/gw<n>]"
    assert re.search(r"PASSED", c["text"]), "в потоке прогона нет строк PASSED (-v)"
    assert "slowest 20 durations" in (out / "task.log").read_text(encoding="utf-8"), "task.log без --durations=20"


def test_T7_exclusive_after_parallel(sess):
    """A11 (R12): тест `exclusive` стартует после конца параллельного прохода; junit — один на набор."""
    c = circle(sess, "--workers", "4", *probe("excl"))
    out = c["out"]
    assert c["code"] == 0, f"круг: код {c['code']}, итоги — {out}"
    cases = junit_cases(out / "task.xml")
    assert len(cases) == 5 and all(x["outcome"] == "passed" for x in cases), \
        f"task.xml: {[(x['id'], x['outcome']) for x in cases]}"
    excl = [x for x in cases if x["id"][1] == "test_probe_exclusive"]
    rest = [x for x in cases if x["id"][1] != "test_probe_exclusive"]
    assert len(excl) == 1, "в task.xml нет монопольного теста"
    end_par = max(float(x["props"]["t1"]) for x in rest)
    assert float(excl[0]["props"]["t0"]) >= end_par, \
        f"монопольный тест стартовал ({excl[0]['props']['t0']}) до конца параллельных ({end_par})"
    t = step_times(out)
    assert t.get("exclusive", {}).get("code") == "0", f"нет шага exclusive в stand.log: {t.get('exclusive')}"


def test_T8_second_test_and_interrupt(sess):
    """A9 (R10) и контракт `test`: второй круг во время первого — код 2; INT круга — код 130, ВМ остаётся."""
    st = sess["st"]
    sess["n"] += 1
    out = sess["base"] / f"circle-{sess['n']}"
    r = st.start("test", out, "--task-tests", "tests/platform/e2e-stand-a2/probes/probe_slow.py")
    r.wait_for(lambda: "start" in step_times(out).get("task", {}), timeout=1800, what="task start круга")
    code, text, _ = st.call("test", sess["base"] / "circle-second", *probe("probe_ok.py"), timeout=300)
    assert code == 2, f"второй test во время круга: код {code}, ожидался 2"
    assert "круг идёт" in text, "второй test не называет причину («круг идёт»)"
    time.sleep(20)
    r.signal(signal.SIGINT)
    code = r.wait(timeout=300)
    st.texts.append(r.text)
    assert code == 130, f"INT круга: код {code}, ожидался 130"
    assert (out / "task.log").exists(), "после INT итоги круга (task.log) не привезены"
    assert len(session_vms(sess["a2"], TASK)) == 1, "после INT круга ВМ сессии нет — она должна остаться"


def test_T9_no_secrets_ips_ids(sess):
    """A13 (R2): в выводе команд, итогах кругов и каталоге сессии нет ключа API, адресов и id ВМ."""
    a2, g = sess["a2"], sess["guard"]
    forbidden = {"значение ключа API": [a2.key], "id проекта": [a2.project] if len(a2.project) >= 3 else [],
                 "id или адрес ВМ": g.watch.leaks()}
    texts = {f"вывод команды {i}": t for i, t in enumerate(sess["st"].texts)}
    for root in (sess["base"], session_dir(TASK)):
        for p in Path(root).rglob("*"):
            if p.is_file() and p.relative_to(root).parts[0] not in ("reports", "foreign-state"):
                texts[str(p)] = p.read_text(encoding="utf-8", errors="replace")
    found = sorted({f"{what} — в {where}" for what, vals in forbidden.items() for v in vals
                    for where, text in texts.items() if v and v in text})
    assert not found, "в выводе, итогах и каталоге сессии — данные окружения:\n" + "\n".join(found)
    assert known_hosts_digest() == sess["kh"], "~/.ssh/known_hosts разработчика изменился"


def test_T10_reaper_keeps_foreign_vm(sess):
    """A8 (R8): ВМ проекта с именем не `e2e-…` старше 10 мин — `reap` её не трогает."""
    f = sess["foreign"]
    assert f.t0, "чужая ВМ не создана"
    wait = f.t0 + 11 * 60 - time.monotonic()
    if wait > 0:
        step("чужой ВМ нет 11 мин — ждём %.0f с", wait)
        time.sleep(wait)
    sess["st"].plain("reap")
    assert f.alive(), f"reap удалил ВМ {f.name} с именем не e2e-… (не ВМ стенда)"


def test_T11_down_deletes_session(sess):
    """A9 (R1): `down` — код 0, ВМ сессии нет, `status` её не показывает."""
    name = vm_name(sess)
    code, _, _ = sess["st"].call("down", None, timeout=900)
    assert code == 0, f"down: код {code}, ожидался 0"
    assert not session_vms(sess["a2"], TASK), "после down ВМ сессии осталась"
    st = sess["st"].plain("status", timeout=120)
    assert name not in st.text, "status после down показывает ВМ сессии"
    assert not (session_dir(TASK) / "known_hosts").exists(), "после down в каталоге сессии остался known_hosts"
