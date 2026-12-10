#!/usr/bin/env python3
"""Операторский жизненный цикл сдачи задания Lab (#42): сдача → проверка → удаление.

Сдача отделена от удаления и не возвращает кандидату доступ:

  finish        зафиксировать `submitted_sha` (HEAD Gitea) и фактически развёрнутый `deployed_sha`
                один раз (повтор не перезаписывает), сохранить immutable снимок кода/материалов сдачи
                и immutable архив очищенной диагностики вне ВМ ДО закрытия, закрыть автодеплой
                задания, отозвать Gitea-доступ, остановить вход/туннель задания (или доказать его
                отсутствие), перевести ВМ в `awaiting_review` и STOPPED с дисками;
  review-start  вручную запустить среду проверки (`review_running`) — только после ПОДТВЕРЖДЁННОГО
                finish (все шаги: снимок кода и архив диагностики сохранены, ВМ STOPPED, revoke
                подтверждён, вход закрыт/доказано отсутствие);
  destroy       вручную удалить ВМ после сдачи; кандидатский доступ не восстанавливается;
  status        показать зафиксированные SHA и фазу без секретов и адресов;
  deadline      штатная проверка срока: до `candidate_deadline` ничего не делает, после (или при
                начатой, но не доведённой сдаче) выполняет тот же полный `finish`.

Это не второй оркестратор: команды вызывают существующие `deploy_assignment` (freeze SHA, lock,
запись состояния), `gitea_api.GiteaClient.revoke` (идемпотентный отзыв с ownership), `yc_vm.py`
(`finish`/`review-start`/`destroy` — облачный lifecycle review-retained) и `install_entry`
(`stop` — закрыть вход/туннель, `verify_absent` — доказать, что их нет).

Конфигурация — существующий private JSON автодеплоя задания (`--deploy-config`). Вход задания:
`--entry-config` (`install_entry stop`), без него сдача НЕ считает вход отсутствующим — выполняется
read-only проверка `install_entry.verify_absent`. Клиент Gitea — из env, как у `deploy_assignment`
(`GITEA_URL`, `GITEA_ADMIN_*`); путь к `yc_vm.py` — `NERAL_YC_VM` (по умолчанию
`e2e/stand/yc/yc_vm.py` этого checkout-а). `deadline` читает срок из state доверенного контроллера
`yc_vm` (`YC_VM_STATE_DIR`, запись 0600 текущего uid, вне git).

Архив диагностики (#45 C1b) читает существующий HTTPS basic-auth вход задания по доверенной
конфигурации контроллера — поле `diagnostics_credentials` конфига задания (private JSON 0600:
origin, CA, файл пароля входа); это НЕ candidate .env, НЕ Gitea state и не пароль в argv.

Коды выхода: 0 — все шаги подтверждены (у `deadline` — «не срок» тоже 0); 2 — отказ/неполная сдача
(state и известные SHA сохранены, повтор безопасен; systemd-таймер повторит попытку). Отзыв web-cookie
Gitea этим путём не доказан — результат остаётся `unverified`.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import archive_diagnostics  # noqa: E402  — immutable архив очищенной диагностики вне ВМ (C1b)
import deploy_assignment  # noqa: E402  — конфигурация/lock/записи автодеплоя и guard сдачи
import fetch_solution  # noqa: E402  — получение точного commit и immutable снимок сдачи
import gitea_api  # noqa: E402  — единственный клиент admin API
import install_entry  # noqa: E402  — закрытие/проверка отсутствия входа и туннеля задания

YC_VM_DEFAULT = os.path.abspath(
    os.path.join(_SCRIPT_DIR, os.pardir, os.pardir, "e2e", "stand", "yc", "yc_vm.py"))
YC_TIMEOUT = 600
PHASE_FINISHING = "finishing"     # сдача зафиксирована, шаги закрытия ещё не все подтверждены
PHASE_FINISHED = "finished"       # входы/доступ закрыты, ВМ STOPPED (awaiting_review)
PHASE_REVIEW = "review_running"   # среду запустил оператор уже после сдачи
PHASE_DESTROYED = "destroyed"     # ВМ удалена вручную
TERMINAL_PHASES = (PHASE_FINISHED, PHASE_REVIEW, PHASE_DESTROYED)
# Метка доверенного контроллера (yc_vm.py `--mode review-retained`): срок — конец работы кандидата.
MODE_REVIEW_RETAINED = "review-retained"
DEFAULT_YC_VM_STATE_DIR = "~/.local/state/neral-yc-vm"
MAX_STATE_BYTES = 64 * 1024
SNAPSHOT_ARCHIVED = "archived"     # immutable снимок кода сдачи сохранён вне ВМ и сверен
SNAPSHOT_FAILED = "failed"
DIAGNOSTICS_ARCHIVED = "archived"  # архив очищенной диагностики сохранён вне ВМ и сверен
DIAGNOSTICS_FAILED = "failed"
# Соответствие запущенной версии сданному коду (#49): running ≠ сданная версия.
SHA_MATCH = "match"             # deployed_sha == submitted_sha: на ВМ работает сданная версия
SHA_MISMATCH = "mismatch"       # на ВМ работает ДРУГАЯ версия; соответствие не подтверждено
SHA_NOT_DEPLOYED = "not_deployed"  # успешного деплоя не было: deployed_sha отсутствует


class LifecycleError(Exception):
    """Отказ жизненного цикла; текст безопасен для печати (без SHA-адресов, ID облака и секретов)."""

    def __init__(self, message, step=None):
        super().__init__(message)
        self.step = step


def yc_vm_path():
    return os.environ.get("NERAL_YC_VM") or YC_VM_DEFAULT


def run_yc(arguments):
    """Один вызов `yc_vm.py` (без shell): stdout/stderr — категории ошибок клиента, без ID и адресов."""
    command = [sys.executable, "-I", yc_vm_path()] + list(arguments)
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=YC_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        raise LifecycleError("yc_vm.py не выполнился (окружение)", step="lifecycle")
    return result.returncode, result.stdout, result.stderr


def _lock(config):
    """Один lock задания (тот же, что у автодеплоя) на всю смену фазы: finish/review-start/destroy
    не переплетаются между собой и с деплоем. Не ждём: занято — отказ, повтор безопасен."""
    fd = deploy_assignment.try_lock(config)
    if fd is None:
        raise LifecycleError("по заданию уже идёт деплой/сдача — повторите", step="lock")
    return fd


def _unlock(fd):
    deploy_assignment._unlock(fd)


def _freeze_locked(config, client=None):
    """Зафиксировать submitted_sha (HEAD Gitea) и deployed_sha один раз. Вызывать под `_lock`."""
    document = deploy_assignment.read_lifecycle(config)
    if document is not None and document.get("frozen") is True:
        return document
    client = client if client is not None else gitea_api.GiteaClient.from_env()
    try:
        submitted = client.head(config.assignment_id)
    except gitea_api.GiteaError as exc:
        raise LifecycleError("HEAD Gitea не прочитан: %s" % exc, step="gitea_head")
    deploy_assignment._validate_sha(submitted)
    last = deploy_assignment.read_last_deployed(config)
    deployed = last["deployed_sha"] if last is not None else None
    document = {
        "assignment_id": config.assignment_id,
        "frozen": True,
        "submitted_sha": submitted,
        "deployed_sha": deployed,
        "phase": PHASE_FINISHING,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    deploy_assignment.write_lifecycle(config, document)
    return document


def freeze(config, client=None):
    """Публичная фиксация сдачи под lock; повтор не перезаписывает SHA."""
    fd = _lock(config)
    try:
        return _freeze_locked(config, client=client)
    except deploy_assignment.DeployError as exc:
        raise LifecycleError(str(exc), step=exc.step or "state")
    finally:
        _unlock(fd)


def _revoke(config, client):
    """Отзыв Gitea: успех — только подтверждённый блок входа. Cookie остаётся `unverified`."""
    client = client if client is not None else gitea_api.GiteaClient.from_env()
    try:
        result = client.revoke(config.assignment_id)
    except gitea_api.PartialRevokeError as exc:
        raise LifecycleError("отзыв Gitea неполный: %s" % exc, step="revoke")
    except (gitea_api.GiteaError, gitea_api.OwnershipError) as exc:
        raise LifecycleError("отзыв Gitea не выполнен: %s" % exc, step="revoke")
    if result.get("blocked") is not True:
        raise LifecycleError("Gitea не подтвердил блокировку входа", step="revoke")
    return {"blocked": True, "tokens_deleted": result.get("tokens_deleted"),
            "keys_deleted": result.get("keys_deleted"),
            "cookie": result.get("cookie", gitea_api.COOKIE_UNVERIFIED)}


def close_entry(assignment_id, entry_config=None):
    """Закрыть вход задания: `stop` по установленной конфигурации либо read-only доказательство
    отсутствия его юнитов. Отсутствие `--entry-config` само по себе ничего не доказывает.

    Конфигурация входа обязана относиться к этому же заданию: `stop` сверяет assignment до
    `systemctl`/`sudo`, иначе чужой unit был бы остановлен вместо своего, а сдача — подтверждена."""
    if entry_config is not None and os.path.lexists(entry_config):
        return install_entry.stop(entry_config, expected_assignment_id=assignment_id)
    return install_entry.verify_absent(assignment_id)


def _snapshot_submission(config, submitted_sha, source=None, fetch=None):
    """Immutable снимок кода/материалов сдачи вне ВМ ДО stop/revoke; запись без секретов.

    Использует проверенный `fetch_solution.fetch_snapshot(..., submission=True)` (без
    checkout/hooks/submodules и исполнения кандидата): существующий снимок того же SHA
    переиспользуется с реальной сверкой manifest/файлов против объектов commit;
    чужой/повреждённый/другого типа — отказ. В lifecycle фиксируются только ссылка (destination),
    commit, размеры и канонический manifest hash — без содержимого файлов и секретов.
    """
    if source is None:
        try:
            source = fetch_solution.GiteaSource.from_env()
        except fetch_solution.FetchError as exc:
            raise LifecycleError("конфигурация источника снимка недействительна: %s" % exc,
                                 step="snapshot") from None
    fetch = fetch or fetch_solution.fetch_snapshot
    try:
        result = fetch(source, config.assignment_id, submitted_sha,
                       config.submission_snapshot_parent, submission=True)
    except (fetch_solution.FetchError, gitea_api.GiteaError) as exc:
        raise LifecycleError("снимок сдачи %s не сохранён: %s" % (submitted_sha[:12], exc),
                             step="snapshot") from None
    manifest = result.get("manifest") or {}
    if manifest.get("assignment_id") != config.assignment_id or manifest.get("commit") != submitted_sha:
        raise LifecycleError("снимок сдачи не относится к этому заданию/SHA", step="snapshot")
    manifest_digest = hashlib.sha256(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return {
        "status": SNAPSHOT_ARCHIVED,
        "assignment_id": config.assignment_id,
        "commit": submitted_sha,
        "destination": result.get("destination"),
        "total_files": manifest.get("total_files"),
        "total_bytes": manifest.get("total_bytes"),
        "manifest_sha256": manifest_digest,
        "reused": result.get("reused"),
    }


def _snapshot_confirmed(document):
    """Снимок сдачи в записи — заархивирован и относится к этому заданию/SHA с валидной ссылкой.

    Отсутствие/отказ/чужой/несовпадающий снимок не подтверждает сдачу: старые terminal-записи без
    снимка (созданные до C1a) не проходят `finish_confirmed` и не разрешают `review-start`.
    """
    snapshot = ((document or {}).get("steps") or {}).get("snapshot") or {}
    if snapshot.get("status") != SNAPSHOT_ARCHIVED:
        return False
    submitted = document.get("submitted_sha")
    if not isinstance(submitted, str) or not submitted:
        return False
    if snapshot.get("assignment_id") != document.get("assignment_id"):
        return False
    if snapshot.get("commit") != submitted:
        return False
    digest = snapshot.get("manifest_sha256")
    if not isinstance(digest, str) or not re.match(r"^[0-9a-f]{64}$", digest):
        return False
    destination = snapshot.get("destination")
    if not isinstance(destination, str) or not destination or "\x00" in destination:
        return False
    return True


def finish_confirmed(document):
    """Подтверждённая сдача: зафиксирована, снимок заархивирован, ВМ STOPPED, revoke и вход доказаны.

    Только по такой записи разрешены `review-start` и удаление ещё существующей ВМ: иначе запуск
    мог бы вернуть кандидату доступ, а запуск/удаление — обойти обязательный immutable-архив сдачи.
    """
    if document is None or document.get("frozen") is not True or \
            document.get("phase") not in TERMINAL_PHASES:
        return False
    if not _snapshot_confirmed(document):
        return False
    if not _diagnostics_confirmed(document):
        return False
    steps = document.get("steps") or {}
    vm = steps.get("vm") or {}
    revoke = steps.get("revoke") or {}
    entry = steps.get("entry") or {}
    return (vm.get("status") == "stopped" and revoke.get("blocked") is True and
            entry.get("status") in ("stopped", "absent_verified"))


def _diagnostics_confirmed(document):
    """Архив диагностики в записи — сохранён и относится к этому заданию/SHA с валидной ссылкой.

    Как и снимок кода: отсутствие/отказ/чужой/несовпадающий архив не подтверждает сдачу. Дополнительно
    сверяются поколение (32-hex) и `submitted_sha` привязка: архив относится к сдаче в целом, а не к
    SHA-attribution отдельных записей.
    """
    archive = ((document or {}).get("steps") or {}).get("diagnostics") or {}
    if archive.get("status") != DIAGNOSTICS_ARCHIVED:
        return False
    submitted = document.get("submitted_sha")
    if not isinstance(submitted, str) or not submitted:
        return False
    if archive.get("assignment_id") != document.get("assignment_id"):
        return False
    if archive.get("submitted_sha") != submitted:
        return False
    if not isinstance(archive.get("generation"), str) or \
            not re.fullmatch(r"[0-9a-f]{32}", archive["generation"]):
        return False
    digest = archive.get("manifest_sha256")
    if not isinstance(digest, str) or not re.match(r"^[0-9a-f]{64}$", digest):
        return False
    destination = archive.get("destination")
    if not isinstance(destination, str) or not destination or "\x00" in destination:
        return False
    return True


def _candidate_secrets(config):
    """Известные контроллеру реквизиты кандидата (user/password Gitea) для повторного исключения
    из сохраняемой диагностики. Только значения полей allowlist; admin-токен и state целиком — нет."""
    try:
        fields = deploy_assignment.render_page.read_gitea_fields(config.gitea_state)
    except deploy_assignment.render_page.Refused:
        # state Gitea обязателен для страницы задания и сдачи; без него архив не полный
        raise LifecycleError("state Gitea не прочитан для повторной очистки диагностики",
                             step="diagnostics") from None
    return (fields["user"], fields["password"])


def _diagnostics_reference(step, document):
    """Зафиксированная lifecycle-ссылка на архив диагностики: шаг archived, относится к этому
    заданию/SHA, с валидными поколением, digest и путём. По ней повтор сдачи сверяет локальный архив
    без сети и без смены поколения. Отсутствующая/повреждённая ссылка — None."""
    if not _diagnostics_confirmed(dict(document, steps={"diagnostics": step})):
        return None
    return {key: step[key] for key in ("status", "assignment_id", "submitted_sha", "generation",
                                       "destination", "manifest_sha256")}


def _archive_diagnostics(config, submitted_sha, archive=None, credentials=None, frozen=None):
    """Immutable архив очищенной диагностики вне ВМ ДО stop/revoke.

    Уже зафиксированная lifecycle-ссылка (`frozen`) имеет приоритет над сетью: после stop/revoke
    HTTPS-вход ВМ недоступен, и это не должно ни превращать подтверждённую сдачу в вечный блокер,
    ни давать выбрать другое поколение. По ссылке локальный архив сверяется с frozen manifest
    digest и файлами (size/sha256) без обращения к ВМ. Без ссылки читается существующий HTTPS
    basic-auth вход по доверенной конфигурации контроллера (`diagnostics_credentials`:
    origin/CA/файл пароля). Partial/stale поколение сохраняется с явным `evidence_partial`;
    ошибка — не сдача. В lifecycle попадают только ссылка/поколение/статусы.
    """
    if frozen is not None:
        try:
            document = archive_diagnostics.verify_local_reference(frozen["destination"], frozen)
        except archive_diagnostics.ArchiveError as exc:
            raise LifecycleError("локальный архив диагностики не прошёл сверку: %s" % exc,
                                 step="diagnostics") from None
        result = dict(frozen, status=DIAGNOSTICS_ARCHIVED,
                      collected_at=document.get("collected_at"), stale=document.get("stale"),
                      evidence_status=document.get("evidence_status"),
                      evidence_partial=document.get("evidence_partial"),
                      source_statuses=document.get("source_statuses"),
                      total_files=document.get("total_files"), total_bytes=document.get("total_bytes"),
                      reused=True)
    else:
        if archive is None:
            try:
                credentials = credentials or archive_diagnostics.load_credentials(
                    config.diagnostics_credentials)
                archive_callable = archive_diagnostics.archive_generation
                transport = archive_diagnostics.Transport()
            except archive_diagnostics.ArchiveError as exc:
                raise LifecycleError("конфигурация источника диагностики недействительна: %s" % exc,
                                     step="diagnostics") from None
            archive = lambda c, s: archive_callable(  # noqa: E731
                transport, credentials, c.assignment_id, s, c.diagnostics_archive_parent,
                known_secrets=_candidate_secrets(c))
        try:
            result = archive(config, submitted_sha)
        except archive_diagnostics.ArchiveError as exc:
            raise LifecycleError("архив диагностики не сохранён: %s" % exc,
                                 step="diagnostics") from None
    if (result.get("assignment_id") != config.assignment_id
            or result.get("submitted_sha") != submitted_sha
            or result.get("status") != DIAGNOSTICS_ARCHIVED):
        raise LifecycleError("архив диагностики не относится к этому заданию/SHA", step="diagnostics")
    return result


def finish(config, client=None, yc=run_yc, entry_config=None, close=None, snapshot=None,
           source=None, fetch=None, archive=None, credentials=None):
    """Сдача: immutable снимок кода → архив диагностики → SHA → закрытие → ВМ STOPPED.

    Снимок сдачи (код/материалы репозитория) и архив очищенной диагностики сохраняются вне ВМ
    ДО любых stop/revoke/close_entry. Ошибка любого из них — не сдача: stop/revoke/close не
    выполняются, фаза `finishing` с шагом failed; повтор доводит шаги и переиспользует уже
    сохранённые архивы того же SHA/поколения с реальной сверкой. Повтор из
    `review_running`/`destroyed` терминальную фазу назад не переписывает (отказ без облачных вызовов).
    """
    fd = _lock(config)
    try:
        existing = deploy_assignment.read_lifecycle(config)
        phase = (existing or {}).get("phase")
        if existing is not None and existing.get("frozen") is True and \
                phase in (PHASE_REVIEW, PHASE_DESTROYED):
            raise LifecycleError(
                "сдача уже прошла (phase=%s): повторный finish не переписывает терминальную фазу"
                % phase, step="finish")
        document = _freeze_locked(config, client)
        problems = []
        steps = {}
        # 0. immutable снимок кода/материалов сдачи вне ВМ — до любого stop/revoke/close_entry.
        try:
            if snapshot is not None:
                steps["snapshot"] = snapshot(config, document["submitted_sha"])
            else:
                steps["snapshot"] = _snapshot_submission(config, document["submitted_sha"],
                                                          source=source, fetch=fetch)
        except LifecycleError as exc:
            previous = document.get("steps") or {}
            steps = dict(previous)
            if previous.get("snapshot", {}).get("status") == SNAPSHOT_ARCHIVED:
                # Архив сдачи уже был подтверждён; повторная сверка не удалась. Сохраняем прежние
                # подтверждённые шаги (vm/revoke/entry/snapshot) и фиксируем явную ошибку
                # revalidation, не создавая противоречивый terminal success с «пустыми» шагами.
                steps["snapshot"] = dict(previous["snapshot"], revalidation_error=str(exc))
                problems.append("snapshot revalidation: %s" % exc)
            else:
                steps["snapshot"] = {"status": SNAPSHOT_FAILED, "step": exc.step}
                problems.append("snapshot: %s" % exc)
            target = PHASE_FINISHING
            if document.get("phase") == PHASE_FINISHED:
                # уже подтверждённая сдача повторной проверкой не откатывается
                target = PHASE_FINISHED
            document = dict(document, steps=steps, problems=problems, phase=target)
            deploy_assignment.write_lifecycle(config, document)
            raise LifecycleError("; ".join(problems), step="snapshot")
        # 0b. immutable архив очищенной диагностики вне ВМ — тоже ДО любого stop/revoke/close_entry.
        #     Уже зафиксированная lifecycle-ссылка сверяется локально без сети и без смены поколения.
        frozen = _diagnostics_reference((document.get("steps") or {}).get("diagnostics"), document)
        try:
            steps["diagnostics"] = _archive_diagnostics(config, document["submitted_sha"],
                                                          archive=archive, credentials=credentials,
                                                          frozen=frozen)
        except LifecycleError as exc:
            previous = document.get("steps") or {}
            if frozen is not None:
                # Архив уже был зафиксирован ссылкой; локальная сверка не удалась — прежние шаги
                # (снимок/ВМ/revoke/вход и сама ссылка) сохраняются, фиксируется явная ошибка
                # revalidation: подтверждённая сдача не откатывается, а поколение не подменяется.
                steps = dict(previous)
                steps["diagnostics"] = dict(previous["diagnostics"], revalidation_error=str(exc))
                problems.append("diagnostics revalidation: %s" % exc)
            else:
                steps["diagnostics"] = {"status": DIAGNOSTICS_FAILED, "step": exc.step}
                problems.append("diagnostics: %s" % exc)
            target = PHASE_FINISHING
            if document.get("phase") == PHASE_FINISHED:
                # уже подтверждённая сдача повторной проверкой не откатывается
                target = PHASE_FINISHED
            document = dict(document, steps=steps, problems=problems, phase=target)
            try:
                deploy_assignment.write_lifecycle(config, document)
            except deploy_assignment.DeployError as error:
                raise LifecycleError(str(error), step="state")
            raise LifecycleError("; ".join(problems), step="diagnostics")
        # Ссылка на архив (assignment/SHA/поколение/destination/digest) устойчиво записывается ДО
        # первого внешнего stop: сбой или crash на yc/revoke/entry не теряет frozen evidence, а retry
        # сверяет локальный архив без зависимости от уже остановленной ВМ и без смены поколения.
        reference = _diagnostics_reference(steps["diagnostics"], document)
        document = dict(document, steps=dict(steps, diagnostics=reference), problems=[],
                        phase=PHASE_FINISHING)
        try:
            deploy_assignment.write_lifecycle(config, document)
        except deploy_assignment.DeployError as exc:
            raise LifecycleError(str(exc), step="state")
        # 1. среда кандидата: метка awaiting_review в облаке, затем STOPPED (диски сохраняются)
        code, _, err = yc(["finish", config.assignment_id])
        steps["vm"] = {"status": "stopped" if code == 0 else "failed", "exit": code}
        if code != 0:
            problems.append("vm: %s"
                            % (err.strip().splitlines()[-1] if err.strip() else "код %d" % code))
        # 2. отзыв доступа кандидата в Gitea (идемпотентно, с ownership)
        try:
            steps["revoke"] = _revoke(config, client)
        except LifecycleError as exc:
            steps["revoke"] = {"status": "failed"}
            problems.append("revoke: %s" % exc)
        # 3. вход/туннель задания: закрытие или доказанное отсутствие; ошибка — не сдача.
        #    Результат обязан относиться к ЭТОМУ заданию: иначе его юниты не закрыты, а сдача — нет.
        try:
            entry = close() if close is not None \
                else close_entry(config.assignment_id, entry_config)
            if entry.get("assignment_id") != config.assignment_id:
                steps["entry"] = {"status": "failed",
                                  "assignment_id": entry.get("assignment_id")}
                problems.append("entry: закрытие относится к другому заданию (%r), а не %r"
                                % (entry.get("assignment_id"), config.assignment_id))
            elif entry.get("status") not in ("stopped", "absent_verified"):
                steps["entry"] = entry
                problems.append("entry: статус %r не подтверждает закрытие входа"
                                % entry.get("status"))
            else:
                steps["entry"] = entry
        except install_entry.EntryError as exc:
            steps["entry"] = {"status": "failed"}
            problems.append("entry: %s" % exc)
        target = PHASE_FINISHING if problems else PHASE_FINISHED
        if document.get("phase") == PHASE_FINISHED:
            # уже подтверждённая сдача повторной проверкой не откатывается
            target = PHASE_FINISHED
        document = dict(document, steps=steps, problems=problems, phase=target)
        try:
            deploy_assignment.write_lifecycle(config, document)
        except deploy_assignment.DeployError as exc:
            raise LifecycleError(str(exc), step="state")
        if problems:
            raise LifecycleError("; ".join(problems), step="finish")
        return document
    finally:
        _unlock(fd)


def _require_finish(document):
    if document is None or document.get("frozen") is not True:
        raise LifecycleError("задание ещё не сдано (finish не выполнялся)", step="review")


def review_start(config, yc=run_yc):
    """Запуск среды проверки: только по подтверждённой сдаче; candidate-доступ не возвращается."""
    fd = _lock(config)
    try:
        document = deploy_assignment.read_lifecycle(config)
        _require_finish(document)
        phase = document.get("phase")
        if phase == PHASE_DESTROYED:
            raise LifecycleError("ВМ задания уже удалена", step="review")
        if not finish_confirmed(document):
            raise LifecycleError(
                "сдача не подтверждена полностью (phase=%s): сначала доведите finish"
                % (phase or "—"), step="review")
        code, _, err = yc(["review-start", config.assignment_id])
        if code != 0:
            raise LifecycleError("review-start не выполнен: %s"
                                 % (err.strip().splitlines()[-1] if err.strip() else "код %d" % code),
                                 step="review")
        document = dict(document, phase=PHASE_REVIEW)
        deploy_assignment.write_lifecycle(config, document)
        return document
    finally:
        _unlock(fd)


def destroy(config, yc=run_yc):
    """Ручное удаление только после подтверждённой сдачи; повтор после удаления безопасен."""
    fd = _lock(config)
    try:
        document = deploy_assignment.read_lifecycle(config)
        _require_finish(document)
        phase = document.get("phase")
        if phase == PHASE_DESTROYED:
            return document
        if not finish_confirmed(document):
            raise LifecycleError("удаление только после подтверждённой сдачи (phase=%s)"
                                 % (phase or "—"), step="destroy")
        # Операторский туннель просмотра (#49) закрывается ДО облачного destroy: иначе он остался бы
        # живым процессом с записью на удалённую ВМ. Кандидатский вход уже закрыт подтверждённой сдачей.
        import examiner_review  # noqa: E402  — локальный импорт: модуль импортирует lab_lifecycle
        try:
            tunnel = examiner_review.stop_tunnel(config)
        except examiner_review.ReviewError as exc:
            raise LifecycleError("туннель просмотра не остановлен: %s" % exc,
                                 step="review_tunnel")
        code, _, err = yc(["destroy", config.assignment_id])
        if code != 0:
            raise LifecycleError("destroy не выполнен: %s"
                                 % (err.strip().splitlines()[-1] if err.strip() else "код %d" % code),
                                 step="destroy")
        document = dict(document, phase=PHASE_DESTROYED,
                        review_tunnel={"status": tunnel["status"]})
        deploy_assignment.write_lifecycle(config, document)
        return document
    finally:
        _unlock(fd)


def sha_status(document):
    """Честное различение сданного кода и реально работающей версии (#49).

    `submitted_sha` (HEAD Gitea на сдаче) и `deployed_sha` (последний успешный деплой ДО сдачи)
    зафиксированы `finish` и не меняются. RUNNING среды не доказывает просмотр сданного решения:
    соответствие подтверждается только их равенством; иначе — явный `mismatch` (на ВМ другая
    версия) или `not_deployed` (успешного деплоя не было). Автоматического redeploy после сдачи
    нет: материалы сдачи (снимок/архив/SHA) остаются неизменными, просмотр при mismatch не
    открывается.
    """
    submitted = (document or {}).get("submitted_sha")
    deployed = (document or {}).get("deployed_sha")
    if not deployed:
        state = SHA_NOT_DEPLOYED
    elif deployed == submitted:
        state = SHA_MATCH
    else:
        state = SHA_MISMATCH
    return {"status": state, "submitted_sha": submitted, "deployed_sha": deployed}


def status(config):
    """Состояние сдачи без секретов: SHA (с явным статусом соответствия), фаза, шаги и проблемы."""
    document = deploy_assignment.read_lifecycle(config)
    if document is None:
        return {"assignment_id": config.assignment_id, "frozen": False, "phase": None}
    return dict(document, sha=sha_status(document))


def read_yc_state(assignment_id, state_dir=None):
    """Прочитать state доверенного контроллера `yc_vm` (0600 текущего uid, вне git).

    Это та же запись, по которой reaper решает судьбу managed ВМ: срок сдачи (`deadline`)
    и актуальный адрес/фаза ВМ после `review-start` (`examiner_review.py`). Чужой/небезопасный
    файл или другой lifecycle — fail closed: запись с адресом ВМ не считается доверенной.
    """
    directory = state_dir or os.environ.get("YC_VM_STATE_DIR") \
        or os.path.expanduser(DEFAULT_YC_VM_STATE_DIR)
    path = os.path.join(directory, assignment_id + ".json")
    try:
        info = os.lstat(path)
    except OSError:
        raise LifecycleError("state доверенного контроллера не найден: срок сдачи неизвестен",
                             step="deadline")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or \
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise LifecycleError("state доверенного контроллера небезопасен (тип/владелец/права)",
                             step="deadline")
    if info.st_size > MAX_STATE_BYTES:
        raise LifecycleError("state доверенного контроллера больше предела", step="deadline")
    try:
        with open(path, "rb") as handle:
            document = json.loads(handle.read(MAX_STATE_BYTES + 1).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise LifecycleError("state доверенного контроллера не разобран", step="deadline")
    if not isinstance(document, dict) or document.get("lifecycle") != MODE_REVIEW_RETAINED:
        raise LifecycleError("ВМ не в режиме review-retained: срок сдачи неизвестен", step="deadline")
    return document


def candidate_deadline(assignment_id, state_dir=None):
    """Срок работы кандидата из state доверенного контроллера `yc_vm`; отсутствие или
    неразборчивый срок — fail closed: сдачу по неизвестному сроку не запускаем."""
    document = read_yc_state(assignment_id, state_dir)
    deadline = document.get("candidate_deadline")
    if isinstance(deadline, bool) or not isinstance(deadline, int) or deadline <= 0:
        raise LifecycleError("candidate_deadline в state неразборчив", step="deadline")
    return deadline


def deadline(config, now=None, yc=run_yc, client=None, entry_config=None, close=None,
             yc_state_dir=None, snapshot=None, source=None, fetch=None, archive=None, credentials=None):
    """Штатная сдача по сроку: до `candidate_deadline` — ничего, после — полный `finish`.

    Уже начатая (`finishing`) сдача доводится каждой попыткой независимо от времени; терминальные
    фазы не трогаются. Ошибка/занятый lock — код 2, таймер повторит (ограниченно, см. unit).
    Удаление (`destroy`) этим путём не выполняется никогда: после сдачи только stop/disks retained.
    """
    now = int(time.time()) if now is None else int(now)
    due = candidate_deadline(config.assignment_id, yc_state_dir)
    document = deploy_assignment.read_lifecycle(config)
    phase = (document or {}).get("phase") if (document or {}).get("frozen") is True else None
    if phase in TERMINAL_PHASES:
        return {"status": phase, "action": "none", "deadline": due}
    if phase != PHASE_FINISHING and now < due:
        return {"status": "not_due", "action": "none", "deadline": due, "left_s": due - now}
    try:
        result = finish(config, client=client, yc=yc, entry_config=entry_config, close=close,
                        snapshot=snapshot, source=source, fetch=fetch, archive=archive,
                        credentials=credentials)
    except LifecycleError as exc:
        raise LifecycleError("сдача по candidate_deadline не завершена: %s" % exc,
                             step="deadline")
    return {"status": result.get("phase"), "action": "finish", "deadline": due}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="lab_lifecycle.py",
        description="Сдача/проверка/удаление среды Lab: finish → review-start → destroy (#42);"
                    " deadline — сдача по сроку кандидата.")
    parser.add_argument("command",
                        choices=("finish", "review-start", "destroy", "status", "deadline"))
    parser.add_argument("--deploy-config", required=True,
                        help="private JSON автодеплоя задания (пути/state, без секретов)")
    parser.add_argument("--entry-config", default=None,
                        help="private JSON входа задания: при finish/deadline остановить его юниты; "
                             "без него finish проверяет отсутствие юнитов")
    args = parser.parse_args(argv)
    try:
        config = deploy_assignment.load_config(args.deploy_config)
        if args.command == "status":
            result = status(config)
        elif args.command == "finish":
            result = finish(config, entry_config=args.entry_config)
        elif args.command == "deadline":
            result = deadline(config, entry_config=args.entry_config)
        elif args.command == "review-start":
            result = review_start(config)
        else:
            result = destroy(config)
    except (LifecycleError, deploy_assignment.DeployError) as exc:
        print("отказ: %s%s" % (exc, (" (шаг: %s)" % exc.step) if getattr(exc, "step", None) else ""),
              file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
