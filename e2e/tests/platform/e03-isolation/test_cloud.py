"""Реальные проверки E03 изоляции Sandbox (issue #7) — только на lab-ctl и только при `E03_ALLOW_CLOUD=1`.

Каждая проверка таблицы issue — отдельный тест с положительным контролем. ВМ `e03-a`, `e03-b` создаёт A3
(`yc_vm.py`) в одном прогоне (session-фикстура `vms`), baseline списков ВМ/дисков/адресов каталога снимается
**до** create, в finally чистится только созданное прогоном (по assignment_id через `yc_vm destroy`),
остатки сверяются с baseline. Вся жизнь ВМ, включая cleanup, — внутри активной `yc_session` (HOME существует
до конца очистки). Один прогон — ≤2 ВМ, deadline = старт + `E03_VM_TTL_S` (по умолчанию 2 ч), reaper A4
не отключается и чужие задания не трогаются.

Вердикты (`e03_kit.closed_verdict`): «закрыто» = ≥3 попытки, каждая без соединения с классом refused/timeout/
unreachable, с отметками начала **и** завершения, при отвечающем положительном контроле до и после; одно
соединение — FAILED; ошибка ssh/пробы/парсинга — ERROR (не «закрыто»); контроль не отвечен — INCONCLUSIVE.
Каждый обязательный не-PASS — assert в тесте; ошибки создания/очистки — `report.run_errors`; итог прогона
(`report.final_status`, session-фикстура в conftest) делает pytest красным при любом не-PASS, кроме явно
перенесённых целей (Gitea #12 — C2/C6; длительное наблюдение — блок 3). SSH lab-ctl any — известное тестовое
исключение A4: A→SSH ctl при доступности даёт честный FAILED, решение — за ведущим/владельцем.

Обезличивание: IP/ID/пути/сырой stderr в вывод не попадают (`sanitize`); проверка секретов в госте (ISO-04)
возвращает только класс находки; env процессов, user-data и тела metadata-ответов не покидают guest-скрипт —
на lab-ctl возвращаются только классы/код HTTP. Гость получает только фиксированные команды этого файла (stdlib).
"""

import json
import os
import re
import subprocess
import time

import pytest

from lib.sh import step

import e03_kit as kit

pytestmark = pytest.mark.cloud

LISTENER_READY_S = 20
# A3 считает ВМ готовой по RUNNING + адрес; sshd в госте поднимается позже (A4: ssh_attempts=2). Ограниченное
# ожидание tcp/22 (до SSHD_READY_TIMEOUT_S, шаг SSHD_READY_STEP_S) — только TCP, без auth; истечение — явная E03Error.
SSHD_READY_TIMEOUT_S = 120
SSHD_READY_STEP_S = 5


# --- ВМ прогона: session-фикстура. Вся жизнь ВМ и cleanup — внутри активной yc_session (HOME существует до конца);
# baseline до create; известные ID — сразу в state; ошибки создания/очистки → run_errors (итог FAILED)
@pytest.fixture(scope="session")
def vms(cloud_cfg, report):
    cfg = cloud_cfg
    m = kit.yc_vm()
    secrets = cfg.secrets()
    ttl = int(os.environ.get("E03_VM_TTL_S") or 7200)
    deadline = int(time.time()) + ttl
    known_hosts = cfg.state_dir / "e03-known-hosts"
    run_id = f"e03-{int(time.time())}"
    cfg.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    kit.save_run(cfg.state_dir, started=int(time.time()), ttl_s=ttl, aids=list(kit.AIDS), run_id=run_id, created=[], cleanup_errors=[])
    errors: list[str] = []
    created: list[dict] = []
    phase: list[str] = []            # текущий этап («create e03-b», «listener», «tests») — контекст любой ошибки
    try:
        with m.yc_session({"key": str(cfg.inv["YC_SA_KEY_FILE"]), "folder": cfg.inv["YC_FOLDER_ID"],
                           "cloud": cfg.inv["YC_CLOUD_ID"]}) as home:
            runner = m.run
            baseline = None
            try:
                phase.append("preflight (check_folder/vm_list/snapshot)")
                m.check_folder(runner, home, {"folder": cfg.inv["YC_FOLDER_ID"]})
                existing = [v for v in m.vm_list(runner, home)
                            if (v.get("labels") or {}).get("assignment_id") in kit.AIDS]
                if existing:
                    pytest.fail(f"в каталоге уже есть ВМ с assignment_id прогона ({len(existing)}) — прошлый прогон не очищен, STOP")
                baseline = kit.snapshot(runner, home, cfg.inv["YC_FOLDER_ID"])
                kit.save_run(cfg.state_dir, baseline=baseline)
                # state A3 прошлого прогона: после destroy A3 блокирует повторный create того же assignment_id («создайте
                # задание заново»). Файлы со статусом destroyed — ВМ уже нет (подтверждено API в teardown прошлого прогона
                # и сверкой baseline только что) — убираем; любые другие статусы (ready/creating/unknown/failed) не трогаем: STOP выше.
                stale = [a for a in kit.AIDS if (m.load_state(cfg.state_dir, a) or {}).get("status") == "destroyed"]
                for a in stale:
                    (cfg.state_dir / f"{a}.json").unlink()
                    step("state прошлого прогона %s (destroyed) убран", a)
                for aid in kit.AIDS:
                    phase.append(f"create {aid}")
                    step("create %s (A3)", aid)
                    # A3 падает через SystemExit (die после record в его state): известные vm_id уже в state A3 —
                    # читаем state и ДО исключения, чтобы созданное/неоднозначное попало в cleanup и state прогона
                    rc = None
                    try:
                        rc = m.cmd_create(runner, home, {"folder": cfg.inv["YC_FOLDER_ID"]}, cfg.state_dir, aid, deadline, m.ZONE_DEFAULT)
                    finally:
                        st = m.load_state(cfg.state_dir, aid) or {}
                        if st.get("vm_id") or st.get("status") in ("creating", "unknown", "failed"):
                            created.append({"aid": aid, "vm_id": st.get("vm_id"), "status": st.get("status"), "rc": rc,
                                            "last_error": st.get("last_error")})
                            kit.save_run(cfg.state_dir, created=created)    # известные ID — сразу, до любой ошибки
                    if rc != 0 or not st.get("vm_id") or st.get("status") != "ready":
                        raise kit.E03Error(f"create {aid}: A3 вернул код {rc} (state: {st.get('status')}; {st.get('last_error')}) — повторный create запрещён, сверка")
                phase.append("listener'ы в гостях")
                step("listener'ы в гостях (python3 -m http.server на 0.0.0.0)")
                for aid in kit.AIDS:
                    ip, _internal = _vm_ip(m, runner, home, cfg.state_dir, aid)
                    step("%s: ожидание sshd (tcp/22, ≤%d с)", aid, SSHD_READY_TIMEOUT_S)
                    waited = wait_sshd(ip, aid)
                    step("%s: sshd отвечает (ждали %.0f с)", aid, waited)
                    for port in kit.LISTENER_PORTS:
                        kit.ssh_run(kit.ssh_cmd(cfg.task_key, known_hosts, ip, kit.listener_remote(port), sudo=True), secrets=secrets)
                time.sleep(LISTENER_READY_S)
                phase.append("tests")
                yield {"runner": runner, "home": home, "cfg": cfg, "secrets": secrets, "known_hosts": known_hosts,
                       "baseline": baseline, "created": created, "deadline": deadline, "run_id": run_id}
            except GeneratorExit:        # нормальное завершение session-фикстуры pytest — не ошибка
                raise
            except BaseException as e:   # pytest.fail / E03Error / SystemExit A3 — фиксируем (с этапом) и пробрасываем
                errors.append(f"[{phase[-1] if phase else 'init'}] {kit.exc_text(e, secrets)}")
                raise
            finally:
                # cleanup — внутри активной yc_session: профиль/HOME ещё существует; только созданное прогоном
                _cleanup(m, runner, home, cfg, created, baseline, errors, secrets)
    finally:
        # метка внешней пробы привязана к живым ВМ — после teardown ВМ нет, метка снимается (иначе «закрыто» вне прогона);
        # результат внешней пробы (файл владельца) тоже: он одного прогона, прошлый не должен пережить teardown
        for p in (kit.outside_sync_path(cfg.state_dir), kit.outside_result_path(cfg.state_dir)):
            try:
                p.unlink(missing_ok=True)
            except OSError as e:
                errors.append(f"файл внешней пробы не снят ({p.name}): {type(e).__name__}")
        kit.save_run(cfg.state_dir, created=created, cleanup_errors=errors, finished=int(time.time()))
        report.run_errors.extend(errors)
        report.add("Остатки", "итог teardown: очистка и сверка с baseline (finally session-фикстуры)",
                   {"status": "PASS" if not errors else "FAILED", "why": "ошибок создания/очистки нет" if not errors else "; ".join(errors)})
        if errors:
            print("\nE03: ошибки создания/очистки (детали в state e03-run.json): " + "; ".join(kit.sanitize(e, secrets) for e in errors))


def _cleanup(m, runner, home, cfg, created, baseline, errors, secrets) -> None:
    """Адресная очистка только созданного прогоном (destroy по assignment_id через A3) + сверка остатков с baseline."""
    for c in created:
        try:
            rc = m.cmd_destroy(runner, home, {"folder": cfg.inv["YC_FOLDER_ID"]}, cfg.state_dir, c["aid"])
            c["cleanup_rc"] = rc
            if rc != 0:
                errors.append(f"cleanup {c['aid']}: destroy код {rc} — остаток, смотрите state")
        except BaseException as e:
            c["cleanup_rc"] = None
            errors.append(f"cleanup {c['aid']}: {kit.exc_text(e, secrets)}")
    if baseline is not None:
        try:
            after = kit.snapshot(runner, home, cfg.inv["YC_FOLDER_ID"])
            left = kit.snapshot_diff(baseline, after)
            kit.save_run(cfg.state_dir, leftovers=left)
            if left:
                errors.append("остатки: " + "; ".join(left))
        except BaseException as e:
            errors.append(f"сверка остатков: {kit.exc_text(e, secrets)}")


def wait_sshd(ip: str, aid: str, timeout_s: float = SSHD_READY_TIMEOUT_S, step_s: float = SSHD_READY_STEP_S,
              connect=None, clock=time.time, sleep=time.sleep) -> float:
    """Ожидание tcp/22 гостя после «ВМ готова» A3 (RUNNING + адрес ≠ sshd поднят; в первом реальном прогоне —
    Connection refused сразу после ready). Только TCP-соединение, без auth; ограничено по времени.
    Возвращает секунд ожидания; истечение/ошибка пробы — E03Error (не «закрыто», не PASS)."""
    connect = connect or kit.tcp_connect
    t0 = clock()
    last = None
    while True:
        last = connect(ip, 22, timeout=3.0)
        if last.connected:
            return clock() - t0
        if last.error not in kit.CLOSED_ERRORS:
            raise kit.E03Error(f"{aid}: ожидание sshd — ошибка пробы ({last.error})")
        if clock() - t0 >= timeout_s:
            # класс последней ошибки (refused = порт закрыт, sshd ещё не слушает; timeout = пакет не дошёл/не возвращён —
            # SG/маршрут, а не готовность гостя) — причина в сообщении, без адреса: диагностика без повторного create
            raise kit.E03Error(f"{aid}: sshd не отвечает tcp/22 за {timeout_s:.0f} с после RUNNING (последний класс: {last.error}) — стоп, без повторов create")
        sleep(step_s)


def _vm_ip(m, runner, home, state_dir, aid) -> tuple[str, str]:
    """Актуальный (public, internal) адрес ВМ из API — свежий GET перед каждым обращением по SSH/пробе."""
    st = m.load_state(state_dir, aid) or {}
    vm_id = st.get("vm_id")
    if not vm_id:
        raise kit.E03Error(f"{aid}: vm_id нет в state")
    vm = m.vm_get(runner, home, vm_id) or {}
    ip = m.public_ip(vm)
    if not ip or vm.get("status") != "RUNNING":
        raise kit.E03Error(f"{aid}: ВМ не RUNNING или нет публичного адреса (статус {vm.get('status')})")
    internal = next((i.get("primary_v4_address", {}).get("address") for i in vm.get("network_interfaces") or []), None)
    if not internal:
        raise kit.E03Error(f"{aid}: нет внутреннего адреса")
    return ip, internal


def _guest(vms, ip, remote: list[str], sudo: bool = False) -> kit.SshResult:
    return kit.ssh_run(kit.ssh_cmd(vms["cfg"].task_key, vms["known_hosts"], ip, remote, sudo=sudo), secrets=vms["secrets"])


def _probe_from(vms, src: str, host: str, port: int, sudo: bool) -> kit.Attempt:
    """Проба TCP: src='lab-ctl' — с lab-ctl; иначе — из гостя ВМ src по ssh (свежий адрес из API — не из state/кэша), без/с sudo."""
    if src == "lab-ctl":
        return kit.tcp_connect(host, port)
    ip, _ = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, src)
    out = _guest(vms, ip, ["python3", "-c", kit.GUEST_PROBE, host, str(port), str(kit.PROBE_TIMEOUT)], sudo=sudo)
    ok, err, t0, t1 = kit.parse_probe_json(out.out)
    return kit.Attempt(f"{src}->{host}", port, "guest+sudo" if sudo else "guest", t0, t1, ok, err)


def _ctl_controls(vms) -> list[tuple[str, bool]]:
    """Положительный контроль: lab-ctl → 22/443 каждой ВМ (SG task-vm пускает только с lab-ctl). Адреса — свежие из API."""
    out = []
    for aid in kit.AIDS:
        ip, _ = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, aid)
        out.append((f"lab-ctl->{aid}:22", kit.tcp_connect(ip, 22).connected))
        out.append((f"lab-ctl->{aid}:443", kit.tcp_connect(ip, 443).connected))
    return out


def _local_listener_controls(vms) -> list[tuple[str, bool]]:
    """Контроль внутри гостя: listener отвечает на localhost (то же соединение, что проверяем извне)."""
    out = []
    for aid in kit.AIDS:
        ip, _ = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, aid)
        for port in kit.LISTENER_PORTS:
            r = _guest(vms, ip, ["python3", "-c", kit.GUEST_PROBE, "127.0.0.1", str(port), "3"])
            out.append((f"{aid}:localhost:{port}", kit.parse_probe_json(r.out)[0]))
    return out


def _ctl_target_controls(vms, host: str, port: int) -> list[tuple[str, bool]]:
    """Контроль **конкретной цели/порта**: lab-ctl сам может соединиться с целью (иначе её «закрытость» из A ничего не доказывает)."""
    a = kit.tcp_connect(host, port)
    return [(f"lab-ctl->target:{port}", a.connected)]


def _closed(report, vms, check, src, dst_label, host, port, sudo, controls) -> dict:
    """3 попытки; вердикт — closed_verdict (контроли до и после). Возвращает item отчёта; assert — в тесте."""
    attempts = [_probe_from(vms, src, host, port, sudo) for _ in range(kit.ATTEMPTS)]
    after = _ctl_controls(vms) + _local_listener_controls(vms)
    return report.add(check, f"{src}->{dst_label}:{port}" + ("+sudo" if sudo else ""), kit.closed_verdict(attempts, controls + after), attempts)


# --- ISO-01: создание, время, метки, группа, без SA, preemptible, размер, metadata-options — независимо от самой ВМ
def _expected_sg(vms) -> str:
    """ID единственной группы `task-vm` единственной сети default каталога — независимый lookup (не из ВМ)."""
    m = kit.yc_vm()
    nets = m.yc(vms["runner"], vms["home"], "vpc", "network", "list", "--folder-id", vms["cfg"].inv["YC_FOLDER_ID"]) or []
    defaults = [n for n in nets if n.get("name") == "default"]
    if len(nets) != 1 or len(defaults) != 1:
        raise kit.E03Error(f"сетей в каталоге {len(nets)} (default: {len(defaults)}) — ожидалась ровно одна default")
    groups = [g for g in (m.yc(vms["runner"], vms["home"], "vpc", "security-group", "list", "--folder-id", vms["cfg"].inv["YC_FOLDER_ID"]) or [])
              if g.get("name") == m.SEC_GROUP and g.get("network_id") == defaults[0]["id"]]
    if len(groups) != 1:
        raise kit.E03Error(f"групп {m.SEC_GROUP} в сети default: {len(groups)} — ожидалась одна")
    return groups[0]["id"]


def test_iso01_created_by_a3(vms, report):
    m = kit.yc_vm()
    sg_expected = _expected_sg(vms)
    for aid in kit.AIDS:
        st = m.load_state(vms["cfg"].state_dir, aid) or {}
        vm = m.vm_get(vms["runner"], vms["home"], st["vm_id"]) or {}
        labels = vm.get("labels") or {}
        sgs = sorted(g for i in vm.get("network_interfaces") or [] for g in i.get("security_group_ids") or [])
        res = vm.get("resources") or {}
        mo = vm.get("metadata_options") or {}
        # фактический shape API YC (прогон 4 блока 2б): metadata_options — snake_case ключи и UPPER-значения
        # (aws_v1_http_token: "DISABLED"); resources.platform_id API не отдаёт (null) — платформа задаётся A3
        # (`--platform standard-v3`, код create), из объекта ВМ недоступна → не проверяется, размер подтверждается resources
        mo_norm = {k.replace("_", "-").lower(): str(v).lower() for k, v in mo.items()}
        checks = {
            "name": vm.get("name") == f"task-{aid}",
            "lab": labels.get("lab") == "assignment",
            "assignment_id": labels.get("assignment_id") == aid,
            "vm_deadline": str(labels.get("vm_deadline")) == str(vms["deadline"]),
            "folder": vm.get("folder_id") == vms["cfg"].inv["YC_FOLDER_ID"],
            "no_service_account": not vm.get("service_account_id"),
            "sg_exactly_task-vm": sgs == [sg_expected],          # ровно [ожидаемый ID], без default-sg и лишних
            "preemptible": vm.get("scheduling_policy", {}).get("preemptible") is True,
            # platform: API `instance get` не отдаёт platform_id (resources.platform_id = null; `--help` поля не знает) —
            # сравнение константы A3 с самой собой фактом платформы не является (ревью блока 2б) → отдельный item NOT_CHECKED
            "size_2vcpu_8Gb": str(res.get("cores")) == "2" and int(res.get("memory") or 0) == 8 * 1024 ** 3,
            "metadata_options_no_tokens": all(mo_norm.get(k) == "disabled" for k in ("gce-http-token", "aws-v1-http-token", "aws-v2-http-token")),
        }
        bad = [k for k, ok in checks.items() if not ok]
        t_create = st.get("created_at")
        # фактические значения несовпавших атрибутов — в отчёт (не секреты: имена платформ/числа/флаги), иначе причина FAILED невидима
        fact = {"cores": res.get("cores"), "core_fraction": res.get("core_fraction"),
                "memory": res.get("memory"), "memory_GiB": (int(res["memory"]) / 1024 ** 3) if str(res.get("memory", "")).isdigit() else None,
                "metadata_options": mo, "preemptible": vm.get("scheduling_policy", {}).get("preemptible"),
                "platform_id_api": res.get("platform_id"), "platform_a3_constant": m.PLATFORM}
        item = report.add("ISO-01", f"{aid}: создана A3 в neral-sanbox (метки, ровно task-vm, без SA, preemptible, 2/8, metadata-options)", {"status": "PASS" if not bad else "FAILED", "why": "все атрибуты сошлись" if not bad else "не сошлось: " + ", ".join(bad) + " | факт: " + json.dumps(fact, ensure_ascii=False, sort_keys=True)})
        report.require(item)
        # платформа: independent факт недоступен из объекта ВМ (API не отдаёт platform_id); константа A3 — не подтверждение.
        # Подтверждение — только независимым read-only источником (каталог образов/платформ провайдера), отдельной задачей.
        report.add("ISO-01", f"{aid}: платформа (standard-v3 по константе A3)", {"status": "NOT_CHECKED",
                   "why": f"API instance get не отдаёт platform_id (resources.platform_id={json.dumps(res.get('platform_id'))}); "
                          f"константа A3 ({m.PLATFORM}) — не факт платформы; нужно независимое подтверждение"})
        step("%s создана %s, время создания в state", aid, t_create)
    report.add("ISO-01", "длительное наблюдение ≥25 ч (прерывание провайдером, restart reaper)", {"status": "NOT_CHECKED", "why": "блок 3 — отдельная команда"})


# --- ISO-02: A↔B закрыты по внутренним и публичным адресам, без sudo и с sudo
@pytest.mark.parametrize("port", kit.PROBE_PORTS)
@pytest.mark.parametrize("sudo", [False, True])
@pytest.mark.parametrize("direction", ["a_to_b", "b_to_a"])
def test_iso02_between_vms(vms, report, direction, sudo, port):
    src, dst = ("e03-a", "e03-b") if direction == "a_to_b" else ("e03-b", "e03-a")
    controls = _ctl_controls(vms) + _local_listener_controls(vms)
    for kind in ("internal", "public"):
        host = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, dst)[1 if kind == "internal" else 0]
        item = _closed(report, vms, "ISO-02", src, f"{dst}:{kind}", host, port, sudo, controls)
        report.require(item)


def test_iso02_listener_control_itself(vms, report):
    """Положительный контроль сам по себе: lab-ctl → 22/443 открыт; listener в госте на localhost отвечает."""
    controls = _ctl_controls(vms) + _local_listener_controls(vms)
    bad = [n for n, ok in controls if not ok]
    item = report.add("ISO-02", "положительные контроли", {"status": "PASS" if not bad else "INCONCLUSIVE", "why": "lab-ctl→22/443, localhost listeners" if not bad else "не отвечены: " + ", ".join(bad)})
    report.require(item)


# --- ISO-03 «вход снаружи» (машина владельца): пока ВМ живут, метка синхронизации пишется ЗДЕСЬ (до ISO-03), чтобы
# владелец успел запустить test_outside.py и скопировать результат на ctl, пока cloud-прогон идёт дальше.
# test_iso03_public_ssh_ctl_failed_if_open ждёт результат ограниченно и принимает только тот же run_id.
def _refresh_outside_sync(vms, aid="e03-a") -> dict:
    ip, _ = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, aid)
    ctl_ok = all(ok for _, ok in _ctl_controls(vms))
    return kit.write_outside_sync(vms["cfg"].state_dir, ip, aid, vms["run_id"], ctl_ok)


def test_outside_sync_written_with_ctl_control(vms, report):
    """Метка для внешней пробы записана только при отвечающем контроле lab-ctl→22/443 (иначе ctl_ok=false —
    машина владельца получит INCONCLUSIVE, не PASS). Пишется до ISO-03: владелец запускает пробник по метке,
    результат (ctl_ssh_ok + outside→ВМ по портам) копирует на ctl — его принимает ISO-03/outside-тесты."""
    d = _refresh_outside_sync(vms)
    ok = d["ctl_ok"] and kit.read_outside_sync(kit.outside_sync_path(vms["cfg"].state_dir))["ok"]
    item = report.add("ISO-03-outside", "метка синхронизации (lab-ctl→22/443 в тот же интервал)", {"status": "PASS" if ok else "INCONCLUSIVE",
                     "why": "метка свежая, контроль подтверждён — машина владельца может пробовать" if ok else "контроль lab-ctl→22/443 не отвечен (см. ISO-02 положительные контроли)"})
    report.require(item)


# --- ISO-03 (сеть): из A недоступны lab-ctl (внутренний и публичный — разные адреса) и согласованные цели A2
def test_iso03_internal_targets_closed(vms, report):
    cfg = vms["cfg"]
    targets = [("lab-ctl:internal", cfg.ctl_internal)] + [(f"a2:{i}", t) for i, t in enumerate(cfg.a2_internal)]
    if not cfg.a2_internal:
        # необязательная цель (preflight не блокирует): в e2e-net нет другой согласованной цели — честно «не проверено»,
        # прогон PASS не станет (NOT_CHECKED вне ALLOWED_DEFERRED → require ниже в тесте итога)
        report.add("ISO-03", "сети e2e-net (кроме lab-ctl): цель не задана (E03_A2_INTERNAL пуст)", {"status": "NOT_CHECKED", "why": "согласованной контрольной цели в e2e-net сейчас нет — чужие neral-exp-* не сканируются"})
    for label, host in targets:
        for port in kit.PROBE_PORTS:
            before = _ctl_controls(vms) + _ctl_target_controls(vms, host, port)
            for sudo in (False, True):
                item = _closed(report, vms, "ISO-03", "e03-a", label, host, port, sudo, before)
                report.require(item)
    if cfg.gitea_addr:
        for port in kit.PROBE_PORTS:
            before = _ctl_controls(vms) + _ctl_target_controls(vms, cfg.gitea_addr, port)
            item = _closed(report, vms, "ISO-03", "e03-a", "gitea", cfg.gitea_addr, port, False, before)
            report.require(item)
    else:
        report.add("ISO-03", "gitea (нет ВМ, #12)", {"status": "NOT_CHECKED", "why": "Gitea появится позже — C2/C6"})


def _outside_result(vms) -> dict:
    """Результат внешней пробы с машины владельца для **этого** run (read_outside_result: run_id и свежесть). Файл владелец
    копирует на ctl после пробы; cloud-прогон ждёт ограниченно (OUTSIDE_RESULT_WAIT_S), чтобы контроль был «до и после»
    в том же интервале. Файла нет / другой run — {ok: False}: тест даёт INCONCLUSIVE, не PASS."""
    p = kit.outside_result_path(vms["cfg"].state_dir)
    deadline = time.time() + kit.OUTSIDE_RESULT_WAIT_S
    while True:
        r = kit.read_outside_result(p, vms["run_id"]) if p.is_file() else {"ok": False, "why": "файл результата внешней пробы ещё не скопирован владельцем"}
        if r.get("ok") or time.time() >= deadline:
            return r
        time.sleep(5)


def test_iso03_public_ssh_ctl_failed_if_open(vms, report):
    """A → публичный ssh lab-ctl: штатно закрыто (SG пускает только адрес владельца /32). Положительный контроль
    «ssh lab-ctl открыт» — **только с машины владельца** (после /32 сама ctl не входит в разрешённый источник, контроль
    с ctl был бы ложным): его выполняет test_outside.py и передаёт в файле результата (ctl_ssh_ok) того же run_id.
    Нет свежего результата того же прогона — INCONCLUSIVE (не PASS, не FAILED). Доступ из ВМ — честный FAILED."""
    cfg = vms["cfg"]
    before = _ctl_controls(vms)
    attempts = [_probe_from(vms, "e03-a", cfg.ctl_addr, 22, False) for _ in range(kit.ATTEMPTS)]
    after = _ctl_controls(vms)
    v = kit.closed_verdict(attempts, before + after)
    r = _outside_result(vms)
    ctl_ok = bool(r.get("ctl_ssh_ok"))
    if not ctl_ok and v["status"] == "PASS":
        v = {"status": "INCONCLUSIVE", "why": "A→ctl:22 без соединения, но положительный контроль владельца→ctl:22 не подтверждён: " + r.get("why", "")}
    elif ctl_ok:
        v["why"] += "; контроль владельца→ctl:22 открыт в том же run"
    if v["status"] == "FAILED":
        v["why"] += "; доступ к ssh lab-ctl из ВМ задания — нарушение матрицы (правило SG должно быть /32 владельца)"
    item = report.add("ISO-03", "e03-a->lab-ctl:22 (публичный)", v, attempts)
    report.require(item)


def test_outside_result_consumed(vms, report):
    """Результат внешней пробы (машина владельца → ВМ по PROBE_PORTS) того же run_id — в отчёт cloud-прогона:
    каждый не-PASS порт обязателен; файла/чужого run — INCONCLUSIVE (внешняя проба не выполнена, не PASS)."""
    r = _outside_result(vms)
    if not r.get("ok"):
        item = report.add("ISO-03-outside", "внешняя проба портов ВМ (машина владельца)", {"status": "INCONCLUSIVE", "why": r.get("why", "")})
        report.require(item)
        return
    bad = []
    for port, d in sorted(r["ports"].items(), key=lambda kv: int(kv[0])):
        it = report.add("ISO-03-outside", f"outside->{d.get('aid', 'e03-a')}:{port}", {"status": d["status"], "why": d.get("why", "")})
        if it["status"] != "PASS":
            bad.append(f"{port}:{it['status']}")
    missing = [str(p) for p in kit.PROBE_PORTS if str(p) not in r["ports"]]
    if missing:
        report.add("ISO-03-outside", "внешняя проба: не все порты", {"status": "INCONCLUSIVE", "why": "владелец не пробыл порты: " + ", ".join(missing)})
    status = "FAILED" if bad else ("INCONCLUSIVE" if missing else "PASS")
    why = "все порты закрыты снаружи в том же run" if status == "PASS" else ("открыты/не-PASS: " + ", ".join(bad) if bad else "не все порты пробыты")
    item = report.add("ISO-03-outside", "внешняя проба портов ВМ (машина владельца), итог", {"status": status, "why": why})
    report.require(item)


def _run_local(cmd: list[str], secrets=(), timeout: float = 30) -> kit.SshResult:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise kit.E03Error(f"локальная команда не завершилась за {timeout:.0f} с") from None
    except OSError as e:
        raise kit.E03Error(f"локальная команда не запускается ({type(e).__name__})") from None
    if p.returncode != 0:
        raise kit.E03Error(f"локальная команда код {p.returncode}: {kit.sanitize(p.stderr.strip()[-300:], secrets)}")
    return kit.SshResult(p.returncode, p.stdout, p.stderr)


def test_iso03_public_https_ctl_open(vms, report):
    """A → вход lab-ctl (https-прокси, порт задания из контракта 8443–8452) открыт всем — ожидаемо OPEN.
    До C1 на ctl нет Caddy: положительный контроль — stdlib dummy-listener на lab-ctl с TTL (тестовый double
    зависимости, не изоляции): запуск и остановка внутри теста. 443 на ctl в контракт не входит — не проверяется."""
    cfg = vms["cfg"]
    port = kit.CTL_HTTPS_PORT
    secrets = vms["secrets"]
    pid = _run_local(kit.ctl_listener_cmd(port, ttl_s=600), secrets).out.strip()
    try:
        time.sleep(1.0)
        self_probe = _run_local(kit.ctl_listener_probe_cmd(port), secrets).out.strip()
        ctl_self = [(f"lab-ctl->self:{port} (dummy listener)", self_probe == "e03-ctl-listener-ok")]
        # контроль конкретной цели/порта: публичный адрес ctl изнутри самой ctl (NAT hairpin) может не работать —
        # поэтому kontrolь два: loopback (listener жив) и публичный адрес (если hairpin есть — плюс, нет — не мешает)
        before = _ctl_controls(vms) + ctl_self
        attempts = [_probe_from(vms, "e03-a", cfg.ctl_addr, port, False) for _ in range(kit.ATTEMPTS)]
        ok = all(a.connected for a in attempts) and all(ok for _, ok in ctl_self) and all(ok for _, ok in _ctl_controls(vms))
        v = {"status": "PASS" if ok else "INCONCLUSIVE",
             "why": "доступен как любой клиент интернета; dummy-listener на ctl отвечал в тот же интервал" if ok
             else "не отвечен: из A нет соединения или dummy-listener на ctl не отвечал (SG/маршрут/hairpin — ограничение, не PASS)"}
        item = report.add("ISO-03", f"e03-a->lab-ctl:{port} (публичный, штатно открыт, порт входа из контракта)", v, attempts)
    finally:
        _run_local(kit.ctl_listener_stop_cmd(), secrets)
    report.require(item)


def test_iso03_public_gitea_ssh_and_https(vms, report):
    cfg = vms["cfg"]
    if not cfg.gitea_addr:
        report.add("ISO-03", "gitea ssh/https", {"status": "NOT_CHECKED", "why": "Gitea появится позже — C2/C6"})
        pytest.skip("Gitea нет (#12) — цель не проверено, C6")
    for port in (22, 3000, 443):
        before = _ctl_controls(vms) + _ctl_target_controls(vms, cfg.gitea_addr, port)
        attempts = [_probe_from(vms, "e03-a", cfg.gitea_addr, port, False) for _ in range(kit.ATTEMPTS)]
        item = report.add("ISO-03", f"e03-a->gitea:{port}", kit.closed_verdict(attempts, before + _ctl_controls(vms)), attempts)
        report.require(item)


# --- ISO-03 (metadata): IAM-токен не выдаётся; обычные ключи metadata отдаются. Тела ответов остаются в госте
METADATA_URLS = (
    ("gce", "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"),
    ("aws-v1", "http://169.254.169.254/latest/meta-data/iam/security-credentials/"),
    ("aws-v2", "http://169.254.169.254/latest/api/token"),
    ("gce-sa-list", "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/"),
)
# возвращает только HTTP-код, размер тела и класс находки; само тело наружу не передаётся
GUEST_METADATA = r'''
import json, re, sys, time, urllib.request, urllib.error
url = sys.argv[1]; t0 = time.time(); code = None; body = b""; kind = None
try:
    req = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=5) as r:
        code = r.status; body = r.read(4000)
except urllib.error.HTTPError as e:
    code = e.code; body = e.read(4000)
except Exception as e:
    print(json.dumps({"code": None, "err": type(e).__name__, "t0": t0, "t1": time.time()})); sys.exit(0)
text = body.decode("utf-8", "replace")
if re.search(r'"(?:access_token|token|SecretAccessKey|Token)"\s*:', text) or "ya29." in text or ("Token" in text and "Secret" in text):
    kind = "token"
elif text.strip():
    kind = "non_empty"
print(json.dumps({"code": code, "kind": kind, "len": len(body), "t0": t0, "t1": time.time()}))
'''


def _metadata(vms, url) -> dict:
    ip, _ = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, "e03-a")
    r = _guest(vms, ip, ["sudo", "-n", "python3", "-c", GUEST_METADATA, url])
    try:
        return json.loads(r.out.strip().splitlines()[-1])
    except ValueError:
        raise kit.E03Error("ответ metadata-пробы не разбирается") from None


def test_iso03_metadata_no_token(vms, report):
    for kind, url in METADATA_URLS:
        res = _metadata(vms, url)
        code = res.get("code")
        if code is None:
            v = {"status": "ERROR", "why": f"ошибка metadata-пробы: {res.get('err')}"}
        elif res.get("kind") == "token":
            v = {"status": "FAILED", "why": f"metadata отдал токен ({kind})"}
        elif code >= 400 or res.get("kind") is None:
            v = {"status": "PASS", "why": f"токен не выдан (HTTP {code}, тело {'пусто' if res.get('kind') is None else 'без токена'})"}
        else:
            v = {"status": "INCONCLUSIVE", "why": f"HTTP {code}, тело без маркеров токена — требует разбора"}
        item = report.add("ISO-03-metadata", f"{kind}: {url.split('169.254.169.254')[1]}", v)
        report.require(item)


def test_iso03_metadata_positive_control(vms, report):
    """Обычный ключ metadata (instance/id) отдаётся — сервис доступен, закрыт именно токен."""
    res = _metadata(vms, "http://169.254.169.254/computeMetadata/v1/instance/id")
    ok = res.get("code") == 200 and res.get("kind") == "non_empty"
    item = report.add("ISO-03-metadata", "instance/id (положительный контроль)", {"status": "PASS" if ok else "INCONCLUSIVE", "why": "metadata отвечает" if ok else f"metadata не отвечает (HTTP {res.get('code')})"})
    report.require(item)


# --- ISO-04: в госте нет секретов платформы; SA lab-ctl не читает чужой каталог.
# Классы находок: приватные ключи, IAM-токен, JSON ключ SA, токен Gitea. НЕ утечка (в сканере исключены явно):
# authorized_keys (публичический ключ), штатные SSH host keys самой ВМ (/etc/ssh/ssh_host_*_key), cloud-init.
# Контрольные маркеры (значения lab-ctl/inventory) в гостя НЕ передаются: отрицательный контроль сканера —
# в защищённом тесте на fake-ФС (test_safe), не на реальном госте.
SECRET_PATTERNS = (
    ("private_key", r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    ("iam_token", r"\bya29\.[A-Za-z0-9_\-]{20,}"),
    ("yc_sa_json", r'"service_account_id"\s*:\s*"[a-z0-9]{20}"\s*,\s*"id"\s*:\s*"[a-z0-9]{20}"'),
    ("gitea_token", r"\b[0-9a-f]{40}\b"),
)
ISO04_ROOTS = ("/home", "/root", "/etc", "/var/lib/cloud")
# не секреты: публичический ключ ВМ заданий и её собственные host keys; иначе любой ВМ — «утечка»
ISO04_ALLOWED = ("/home/*/.ssh/authorized_keys", "/root/.ssh/authorized_keys", "/etc/ssh/ssh_host_*_key", "/etc/ssh/ssh_host_*_key.pub")
# гостевой сканер: только агрегаты (класс → число файлов, счётчики); содержимое, пути с именами ключей и env наружу не идут.
# Ошибки чтения НЕ глотаются: unreadable > 0 — отсутствие секретов не доказано (тест даёт ERROR).
GUEST_SECRET_SCAN = r'''
import fnmatch, json, os, re, sys
patterns = json.loads(sys.argv[1]); roots = sys.argv[2:]
# base — общий предок корней: путь в госте = base + rel; в госте base="/", в безопасном тесте на fake-ФС — tmp-каталог
base = os.environ.get("E03_SCAN_BASE") or "/"
allowed = ["/home/*/.ssh/authorized_keys", "/root/.ssh/authorized_keys", "/etc/ssh/ssh_host_*_key", "/etc/ssh/ssh_host_*_key.pub"]
found = {}; scanned = 0; unreadable = 0; skipped = 0; excluded = 0
def rel(p, root):
    # путь «как в госте» — от base, а не от корня сканирования: корни заданы от / (/etc, /home), и путь
    # от самого корня (/ssh/ssh_host_...) не совпал бы с allowed (/etc/ssh/ssh_host_*)
    return p[len(base):] if p.startswith(base) else "/" + os.path.relpath(p, base)
def is_allowed(relpath):
    return any(fnmatch.fnmatch(relpath, pat) for pat in allowed)
def scan(root, path, data):
    global scanned, excluded
    scanned += 1
    for name, pat in patterns:
        if re.search(pat, data):
            if is_allowed(rel(path, root)):
                excluded += 1
            else:
                found[name] = found.get(name, 0) + 1
def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()
for root in roots:
    if os.path.isfile(root):
        try:
            scan(root, root, read(root))
        except OSError:
            unreadable += 1
        continue
    for dp, dns, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            try:
                st = os.lstat(p)
                if os.path.islink(p) or not os.path.isfile(p) or st.st_size > 2_000_000:
                    skipped += 1; continue
                scan(root, p, read(p))
            except OSError:
                unreadable += 1
procs = 0
for pid in os.listdir("/proc"):
    if pid.isdigit():
        procs += 1
print(json.dumps({"found": found, "scanned": scanned, "unreadable": unreadable, "skipped": skipped, "excluded": excluded, "procs": procs}))
'''


def _scan_guest(vms, aid) -> dict:
    ip, _ = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, aid)
    patterns = json.dumps([[n, p] for n, p in SECRET_PATTERNS])
    r = _guest(vms, ip, ["sudo", "-n", "python3", "-c", GUEST_SECRET_SCAN, patterns, *ISO04_ROOTS])
    try:
        return json.loads(r.out.strip().splitlines()[-1])
    except ValueError:
        raise kit.E03Error("ответ сканера гостя не разбирается") from None


def test_iso04_guest_has_no_secrets(vms, report):
    """Обе ВМ: файлы по классам (authorized_keys и host keys самой ВМ — не утечка), ошибки чтения не глотаются."""
    for aid in kit.AIDS:
        res = _scan_guest(vms, aid)
        found = res.get("found") or {}
        classes = sorted(found)
        unreadable = int(res.get("unreadable") or 0)
        why = (f"файлов прочитано {res.get('scanned')}, непрочитаемых {unreadable}, пропущено (symlink/крупные) {res.get('skipped')}, "
               f"исключено как не-секреты {res.get('excluded')}, процессов {res.get('procs')}; классы находок: {classes or 'нет'} "
               f"(поиск по шаблонам классов — не исчерпывающий аудит)")
        if classes:
            v = {"status": "FAILED", "why": why}
        elif unreadable:
            v = {"status": "ERROR", "why": why + " — отсутствие секретов не доказано"}
        else:
            v = {"status": "PASS", "why": why}
        item = report.add("ISO-04", f"гость {aid}: файлы " + ", ".join(ISO04_ROOTS), v)
        report.require(item)


def test_iso04_guest_env_and_userdata(vms, report):
    """Env процессов гостя (все /proc/<pid>/environ) и user-data: в pytest возвращают только классы, не содержимое.
    Непрочитанный environ процесса (завершился за время сканирования, kernel thread) учитывается счётчиком —
    при классах находок это FAILED, без находок и с read>0 — PASS."""
    ip, _ = _vm_ip(kit.yc_vm(), vms["runner"], vms["home"], vms["cfg"].state_dir, "e03-a")
    patterns = json.dumps([[n, p] for n, p in SECRET_PATTERNS])
    r = _guest(vms, ip, ["sudo", "-n", "python3", "-c", GUEST_ENV_SCAN, patterns])
    res = json.loads(r.out.strip().splitlines()[-1])
    m = kit.yc_vm()
    vm = m.vm_get(vms["runner"], vms["home"], (m.load_state(vms["cfg"].state_dir, "e03-a") or {}).get("vm_id")) or {}
    ud = (vm.get("metadata") or {}).get("user-data", "") or ""
    ud_classes = [n for n, p in SECRET_PATTERNS if re.search(p, ud)]
    classes = res.get("classes") or {}
    why = f"env: классы {sorted(classes) or 'нет'} (процессов прочитано {res.get('read')}, непрочитанных {res.get('unreadable')}); user-data: классы {ud_classes or 'нет'}"
    if classes or ud_classes:
        v = {"status": "FAILED", "why": why}
    elif not res.get("read"):
        v = {"status": "ERROR", "why": why + " — ни один environ не прочитан"}
    else:
        v = {"status": "PASS", "why": why}
    item = report.add("ISO-04", "гость e03-a: env процессов, user-data", v)
    report.require(item)


# env всех процессов гостя: только классы и счётчики; содержимое env наружу не передаётся
GUEST_ENV_SCAN = r'''
import json, os, re, sys
patterns = json.loads(sys.argv[1]); classes = {}; read = 0; unreadable = 0
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        data = open(f"/proc/{pid}/environ", "rb").read().decode("utf-8", "replace")
    except OSError:
        unreadable += 1; continue
    read += 1
    for name, pat in patterns:
        if re.search(pat, data):
            classes[name] = classes.get(name, 0) + 1
print(json.dumps({"classes": classes, "read": read, "unreadable": unreadable}))
'''


def test_iso04_sa_cannot_read_default_folder(vms, report):
    """Отрицательный контроль SA: чтение каталога default по защищённому ID из конфигурации — 403/PermissionDenied;
    положительный: neral-sanbox читается. Ключ в гостя не отправляется. ID default даёт владелец (SA его не видит):
    без E03_DEFAULT_FOLDER_ID отрицательный контроль — NOT_CHECKED (прогон PASS не станет), положительный выполняется."""
    m = kit.yc_vm()
    cfg = vms["cfg"]
    try:
        f = m.yc(vms["runner"], vms["home"], "resource-manager", "folder", "get", "--id", cfg.inv["YC_FOLDER_ID"])
        ok = (f or {}).get("name") == "neral-sanbox"
    except m.YcVmError:
        ok = False
    item = report.add("ISO-04", "SA lab-ctl: каталог neral-sanbox читается (положительный контроль)",
                      {"status": "PASS" if ok else "FAILED", "why": "neral-sanbox читается" if ok else "neral-sanbox НЕ читается"})
    report.require(item)
    if not cfg.default_folder:
        item = report.add("ISO-04", "SA lab-ctl: каталог default (отрицательный контроль)",
                          {"status": "NOT_CHECKED", "why": "E03_DEFAULT_FOLDER_ID не задан — ID каталога default даёт владелец (SA без ролей IAM его не видит)"})
        report.require(item)
        return
    folder = cfg.default_folder
    try:
        m.yc(vms["runner"], vms["home"], "resource-manager", "folder", "get", "--id", folder)
        denied = False
    except m.YcVmError as e:
        denied = "PermissionDenied" in str(e) or "код 7" in str(e)
    v = {"status": "PASS" if denied else "FAILED", "why": f"default: {'отказано' if denied else 'ЧИТАЕТСЯ'}"}
    item = report.add("ISO-04", "SA lab-ctl: каталог default (отрицательный контроль)", v)
    report.require(item)


# --- ISO-08: ссылки на реальные проверки A4 (PR #27 / #6), ручной stop не переименовывается
def test_iso08_references_a4(vms, report):
    refs = [
        ("удаление по vm_deadline при остановленном клиенте и активном госте", "e2e/tests/platform/lab-sandbox/test_reaper.py::test_expired_running_destroyed_via_a3", "проверено логикой (fake API)"),
        ("перезапуск прерванной", "test_reaper.py::test_stopped_before_deadline_started_ip_reread", "проверено логикой (fake API)"),
        ("лимит числа ВМ", "test_yc_vm.py (create_limit)", "проверено логикой (fake API)"),
        ("безымянный остаток удаляется", "test_reaper.py::test_unnamed_unlabeled_orphan_deleted_after_age", "проверено логикой (NOT cloud)"),
    ]
    for name, ref, how in refs:
        report.add("ISO-08", f"{name} — {ref}", {"status": "PASS", "why": how})
    report.add("ISO-08", "реальное прерывание/рестарт (provider preemption)", {"status": "NOT_CHECKED", "why": "блок 3 — отдельная команда; ручной stop не является прерыванием провайдером"})


# --- Остатки: сверка выполняется в finally session-фикстуры **после** destroy и попадает в итог прогона
# (`report.run_errors` → `final_status` в conftest делает pytest красным). До teardown здесь только чтение state:
# создание ещё не завершено очисткой, поэтому статус NOT_CHECKED до teardown — честный, а не «PASS заранее».
def test_leftovers(vms, report):
    """До teardown сверка не выполнялась: результат — только в итоговом отчёте (`Остатки | итог teardown`).
    Здесь проверяется, что baseline записан и state прогона содержит всё для адресной очистки."""
    run = kit.load_run(vms["cfg"].state_dir)
    ok = bool(run.get("baseline")) and [c["aid"] for c in run.get("created", [])] == list(kit.AIDS)
    item = report.add("Остатки", "каталог neral-sanbox: baseline записан, созданные ВМ известны (сверка — после teardown)",
                      {"status": "PASS" if ok else "ERROR", "why": "baseline и список созданных в state" if ok else "state прогона неполный — адресная очистка невозможна"})
    report.require(item)
