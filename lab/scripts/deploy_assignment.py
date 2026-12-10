#!/usr/bin/env python3
"""Автодеплой задания с `lab_ctl`: точный SHA из Gitea → ВМ задания → страница и статус (#37 блок 2b).

Одна команда `deploy` соединяет штатные компоненты платформы, а не повторяет их:

1. `fetch_solution.fetch_snapshot` — получение точного commit из Gitea и проверенный снимок
   (Gitea-источник из env: `GITEA_URL`, `GITEA_DEPLOY_USER`, `GITEA_DEPLOY_TOKEN_FILE`);
2. `deliver_solution.deliver_prepared` — доставка ЭТОГО снимка по ssh доверенному receiver-у ВМ
   (без второго mirror/clone);
3. `deliver_solution.run_remote_deploy` — тот же SSH-допуск вызывает платформенный entrypoint ВМ
   `lab_dispatch.py deploy`: активация release (`activate_solution`) и обновление страницы задания
   (`render_page`);
4. локальная запись успешного SHA на `lab_ctl` (единственное состояние опроса, которое нужно таймеру).

`poll-once` — один цикл опроса Gitea: читает SHA ветки `main` (`gitea_api.GiteaClient.head`), не
повторяет уже успешно развёрнутый SHA, ставит commit status `pending` до попытки и `success`/`failure`
после неё и вызывает тот же `deploy`. Новый пуш во время деплоя попадёт в следующий цикл: очереди
нет, один lock на задание (`flock`), поэтому параллельный таймер ждёт и получает `busy`. Сбой деплоя
или самого Gitea не выдаётся за успех, а последний успешный SHA не стирается.

Конфигурация конкретного задания — private JSON вне git (`0600`), только пути/идентификаторы/выбор
компонентов; это не registry и не общий config framework:

    {
      "assignment_id": "larch-01",
      "components": ["bi"],
      "snapshot_parent": "/var/lib/neral-lab/snapshots",
      "submission_snapshot_parent": "/var/lib/neral-lab/submission-snapshots",
      "diagnostics_archive_parent": "/var/lib/neral-lab/diagnostics-archives",
      "diagnostics_credentials": "/var/lib/neral-lab/diagnostics/larch-01.json",
      "assignment_state": "/var/lib/neral-lab/a3/larch-01.json",
      "ssh_key": "/var/lib/neral-lab/ssh/larch-01",
      "known_hosts": "/var/lib/neral-lab/ssh/known_hosts",
      "gitea_state": "/var/lib/neral-lab/gitea/larch-01.json",
      "task_file": "/opt/neral/lab/template/larch_valley/README.md",
      "state_dir": "/var/lib/neral-lab/deploy"
    }

`gitea_state` — state, который пишет `gitea_api.create_assignment` (логин/пароль кандидата для
страницы); `assignment_state` — защищённый A3-кэш (`public_ip`, `vm_id`), который читает доставка.
Admin-токен Gitea и ключи остаются на `lab_ctl` и в документах страницы не передаются.

Локальные тесты подменяют только внешние API (Gitea-клиент, сетевой слой получения, ssh/docker) и
проверяют настоящие fetch/delivery/receiver/activation/render на tempFS. Реальные Gitea, SSH, Docker
и ВМ этим блоком не проверяются: это отдельная живая приёмка на стенде.
"""

import argparse
import fcntl
import json
import os
import stat
import sys
import time

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import deliver_solution  # noqa: E402  — доставка проверенного снимка и вызов entrypoint-а ВМ
import fetch_solution  # noqa: E402  — получение точного commit и снимок
import gitea_api  # noqa: E402  — единственный клиент admin API (head/set-status)
import render_page  # noqa: E402  — поля кандидата и текст задания для страницы

CONFIG_FIELDS = frozenset({"assignment_id", "components", "snapshot_parent",
                           "submission_snapshot_parent", "diagnostics_archive_parent",
                           "diagnostics_credentials", "assignment_state", "ssh_key",
                           "known_hosts", "gitea_state", "task_file", "state_dir"})
MAX_CONFIG_BYTES = 64 * 1024
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
LOCK_NAME = ".lock"
LAST_DEPLOY_NAME = "last-deploy.json"
LIFECYCLE_NAME = "lifecycle.json"       # сдача задания (#42): замороженные SHA и фаза review; пишет lab_lifecycle.py
STATUS_PENDING = "деплой запущен платформой"
STATUS_CONTEXT_LIMIT = 255


class DeployError(Exception):
    """Отказ автодеплоя; текст безопасен для печати (без секретов, адресов и сырого вывода)."""

    def __init__(self, message, step=None):
        super().__init__(message)
        self.step = step


class Config:
    """Проверенная конфигурация задания (private JSON): только пути, ID и выбор компонентов."""

    def __init__(self, document):
        self.assignment_id = document["assignment_id"]
        self.components = list(document["components"])
        self.snapshot_parent = document["snapshot_parent"]
        self.submission_snapshot_parent = document["submission_snapshot_parent"]
        self.diagnostics_archive_parent = document["diagnostics_archive_parent"]
        self.diagnostics_credentials = document["diagnostics_credentials"]
        self.assignment_state = document["assignment_state"]
        self.ssh_key = document["ssh_key"]
        self.known_hosts = document["known_hosts"]
        self.gitea_state = document["gitea_state"]
        self.task_file = document["task_file"]
        self.state_dir = document["state_dir"]

    def __repr__(self):
        return "Config(%r)" % self.assignment_id


def _no_duplicates(pairs):
    document = {}
    for key, value in pairs:
        if key in document:
            raise DeployError("повторяющийся ключ в конфигурации задания", step="config")
        document[key] = value
    return document


def _read_private_json(path, label):
    """Обычный файл 0600 нашего uid, без symlink; больше предела — отказ."""
    try:
        info = os.lstat(path)
    except OSError:
        raise DeployError("%s не найден" % label, step="config")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise DeployError("%s должен быть обычным файлом, не symlink" % label, step="config")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != PRIVATE_FILE_MODE:
        raise DeployError("%s должен принадлежать текущему пользователю с правами 0600" % label,
                          step="config")
    if info.st_size > MAX_CONFIG_BYTES:
        raise DeployError("%s больше предела" % label, step="config")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise DeployError("%s не читается" % label, step="config")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise DeployError("%s не разобран (ожидается JSON)" % label, step="config")


def load_config(path):
    """Прочитать конфигурацию задания: allowlist полей, абсолютные пути, явные компоненты."""
    document = _read_private_json(path, "конфигурация задания")
    if not isinstance(document, dict) or set(document) != CONFIG_FIELDS:
        raise DeployError("конфигурация задания не соответствует формату", step="config")
    assignment_id = document["assignment_id"]
    if not isinstance(assignment_id, str) or not gitea_api.ASSIGNMENT_RE.fullmatch(assignment_id):
        raise DeployError("неверный assignment id в конфигурации", step="config")
    components = document["components"]
    if not isinstance(components, list) or not components or \
            not all(isinstance(item, str) for item in components):
        raise DeployError("неверный список компонентов в конфигурации", step="config")
    for component in components:
        if component not in ("dags", "dbt", "bi"):
            raise DeployError("неизвестный компонент в конфигурации: %s" % component, step="config")
    if len(set(components)) != len(components):
        raise DeployError("компонент указан дважды в конфигурации", step="config")
    for field in ("snapshot_parent", "submission_snapshot_parent", "diagnostics_archive_parent",
                  "diagnostics_credentials", "assignment_state", "ssh_key",
                  "known_hosts", "gitea_state", "task_file", "state_dir"):
        value = document[field]
        if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
            raise DeployError("недопустимый путь в конфигурации: %s" % field, step="config")
    return Config(document)


def _ensure_private_dir(path):
    if not os.path.lexists(path):
        try:
            os.mkdir(path, PRIVATE_DIR_MODE)
        except OSError:
            raise DeployError("каталог state автодеплоя не создаётся", step="state")
    else:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise DeployError("каталог state автодеплоя небезопасен (тип)", step="state")
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != PRIVATE_DIR_MODE:
            raise DeployError("каталог state автодеплоя небезопасен (владелец/права)", step="state")


def _assignment_dir(config):
    path = os.path.join(config.state_dir, config.assignment_id)
    _ensure_private_dir(config.state_dir)
    _ensure_private_dir(path)
    return path


def try_lock(config):
    """Один lock на задание: None — уже занято другим циклом/командой."""
    directory = _assignment_dir(config)
    try:
        fd = os.open(os.path.join(directory, LOCK_NAME),
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, PRIVATE_FILE_MODE)
    except OSError:
        raise DeployError("lock-файл автодеплоя не создаётся", step="state")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _unlock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def last_deployed_path(config):
    return os.path.join(_assignment_dir(config), LAST_DEPLOY_NAME)


def read_last_deployed(config):
    """Локальная запись последнего успешного деплоя; None — успешных попыток не было."""
    path = last_deployed_path(config)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise DeployError("запись последнего деплоя не читается", step="state")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise DeployError("запись последнего деплоя небезопасна (тип)", step="state")
    try:
        with open(path, "rb") as handle:
            document = json.loads(handle.read(MAX_CONFIG_BYTES).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise DeployError("запись последнего деплоя повреждена", step="state")
    if not isinstance(document, dict) or document.get("assignment_id") != config.assignment_id or \
            not isinstance(document.get("deployed_sha"), str) or \
            not gitea_api.SHA_RE.fullmatch(document["deployed_sha"]):
        raise DeployError("запись последнего деплоя повреждена", step="state")
    return document


def write_last_deployed(config, sha):
    """Записать успешный SHA атомарно; отказ деплоя эту запись не трогает."""
    _write_private_json(config, LAST_DEPLOY_NAME, {
        "assignment_id": config.assignment_id, "deployed_sha": sha,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})


def _write_private_json(config, name, document):
    """Атомарная private-запись задания (0600): часть формата записи деплоя и сдачи."""
    raw = (json.dumps(document, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    path = os.path.join(_assignment_dir(config), name)
    temp = path + ".tmp.%d" % os.getpid()
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     PRIVATE_FILE_MODE)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise DeployError("%s не сохраняется" % name, step="state")


def read_lifecycle(config):
    """Запись сдачи задания (None — сдача не фиксировалась); повреждённая — отказ."""
    path = os.path.join(_assignment_dir(config), LIFECYCLE_NAME)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise DeployError("запись сдачи не читается", step="state")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise DeployError("запись сдачи небезопасна (тип)", step="state")
    try:
        with open(path, "rb") as handle:
            document = json.loads(handle.read(MAX_CONFIG_BYTES).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise DeployError("запись сдачи повреждена", step="state")
    if not isinstance(document, dict) or document.get("assignment_id") != config.assignment_id:
        raise DeployError("запись сдачи относится к другому заданию", step="state")
    return document


def write_lifecycle(config, document):
    """Записать состояние сдачи атомарно (0600); замороженные SHA не перезаписываются вызывающим."""
    _write_private_json(config, LIFECYCLE_NAME, document)


def ensure_open(config):
    """Сданное задание не деплоится: submitted/deployed SHA зафиксированы, новый push их не подменяет."""
    document = read_lifecycle(config)
    if document is not None and document.get("frozen") is True:
        raise DeployError("задание сдано: деплой закрыт (submitted_sha зафиксирован)", step="lifecycle")


def page_document(config, gitea_url):
    """Поля страницы для ВМ: реквизиты кандидата и текст задания, без admin-токена и state целиком."""
    try:
        gitea = render_page.read_gitea_fields(config.gitea_state)
        task = render_page.read_task(config.task_file)
    except render_page.Refused as exc:
        raise DeployError("поля страницы задания не прочитаны: %s" % exc, step="page")
    if gitea["assignment"] != config.assignment_id:
        raise DeployError("state Gitea относится к другому заданию", step="page")
    return {
        "assignment": config.assignment_id,
        "user": gitea["user"],
        "password": gitea["password"],
        "gitea_url": gitea_url,
        "task": task,
    }


def _validate_sha(sha):
    if not isinstance(sha, str) or not gitea_api.SHA_RE.fullmatch(sha):
        raise DeployError("неверный sha: ожидается полный 40-hex commit SHA", step="input")
    return sha


def _deploy_locked(config, sha, client, transport=None, ssh_binary=None):
    """Путь точного деплоя: fetch → delivery → активация на ВМ → страница; lock уже взят.
    Сданное задание (lifecycle.frozen) не деплоится — последующий push не подменяет сданную версию."""
    ensure_open(config)
    assignment_id = config.assignment_id
    try:
        source = fetch_solution.GiteaSource.from_env()
        snapshot = fetch_solution.fetch_snapshot(source, assignment_id, sha, config.snapshot_parent,
                                                 transport=transport)
    except (fetch_solution.FetchError, gitea_api.GiteaError) as exc:
        raise DeployError("получение %s не выполнено: %s" % (sha[:12], exc), step="fetch")
    try:
        delivery = deliver_solution.deliver_prepared(
            snapshot, assignment_id, sha, config.assignment_state, config.ssh_key,
            config.known_hosts, ssh_binary=ssh_binary)
    except deliver_solution.DeliveryError as exc:
        raise DeployError("доставка %s не выполнена: %s" % (sha[:12], exc), step="delivery")
    page = page_document(config, client.base_url)
    try:
        ack = deliver_solution.run_remote_deploy(
            assignment_id, sha, config.components, page, config.assignment_state, config.ssh_key,
            config.known_hosts, ssh_binary=ssh_binary)
    except deliver_solution.DeliveryError as exc:
        raise DeployError("активация %s не подтверждена: %s" % (sha[:12], exc), step="activation")
    if ack["status"] != "deployed":
        # шаг берётся из state активации ВМ: он точнее локальной стадии «activation»
        raise DeployError("активация %s не выполнена (шаг: %s)" % (sha[:12], ack["step"]),
                          step=ack["step"] or "activation")
    if ack["page"] != "written":
        raise DeployError("release %s активирован, но страница задания не обновлена" % sha[:12],
                          step="page")
    deployed_sha = ack["deployed_sha"] or sha
    write_last_deployed(config, deployed_sha)
    return {
        "status": "deployed",
        "assignment_id": assignment_id,
        "commit": sha,
        "deployed_sha": deployed_sha,
        "delivery": delivery["status"],
        "files": delivery["files"],
        "page": ack["page"],
    }


def deploy_exact(config, sha, client=None, transport=None, ssh_binary=None):
    """Одна команда: точный SHA → снимок → доставка → активация на ВМ → страница задания."""
    _validate_sha(sha)
    client = client if client is not None else gitea_api.GiteaClient.from_env()
    fd = try_lock(config)
    if fd is None:
        raise DeployError("другая операция по заданию уже выполняется", step="lock")
    try:
        return _deploy_locked(config, sha, client, transport=transport, ssh_binary=ssh_binary)
    finally:
        _unlock(fd)


def _set_status(client, assignment_id, sha, state, description):
    if len(description) > STATUS_CONTEXT_LIMIT:
        description = description[:STATUS_CONTEXT_LIMIT]
    try:
        return client.set_status(assignment_id, sha, state, description)
    except gitea_api.GiteaError as exc:
        raise DeployError("статус Gitea %s не записан: %s" % (state, exc), step="gitea_status")


def poll_once(config, client=None, transport=None, ssh_binary=None):
    """Один цикл опроса Gitea: main HEAD → точный деплой → commit status."""
    client = client if client is not None else gitea_api.GiteaClient.from_env()
    fd = try_lock(config)
    if fd is None:
        return {"status": "busy", "assignment_id": config.assignment_id}
    try:
        ensure_open(config)
        try:
            sha = client.head(config.assignment_id)
        except gitea_api.GiteaError as exc:
            raise DeployError("опрос Gitea не удался: %s" % exc, step="gitea_head")
        previous = read_last_deployed(config)
        if previous is not None and previous["deployed_sha"] == sha:
            return {"status": "skipped", "assignment_id": config.assignment_id, "commit": sha,
                    "deployed_sha": sha}
        _set_status(client, config.assignment_id, sha, "pending", STATUS_PENDING)
        try:
            result = _deploy_locked(config, sha, client, transport=transport,
                                    ssh_binary=ssh_binary)
        except DeployError as exc:
            # Отказ не выдаётся за успех и не стирает прежний успешный SHA: его запись не тронута.
            try:
                _set_status(client, config.assignment_id, sha, "failure",
                            "деплой не удался (шаг: %s)" % (exc.step or "deploy"))
            except DeployError as status_exc:
                raise DeployError("%s; %s" % (exc, status_exc), step=exc.step)
            raise
        status = _set_status(client, config.assignment_id, sha, "success",
                             "развёрнут %s" % sha[:12])
        return dict(result, gitea_status=status)
    finally:
        _unlock(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="deploy_assignment.py",
        description="Автодеплой точного SHA задания с lab_ctl (fetch → delivery → активация → статус).")
    subparsers = parser.add_subparsers(dest="command", required=True)
    deploy_parser = subparsers.add_parser("deploy", help="развернуть точный SHA задания")
    deploy_parser.add_argument("--config", required=True, help="private JSON конфигурации задания")
    deploy_parser.add_argument("--sha", required=True, help="полный 40-hex commit SHA")
    poll_parser = subparsers.add_parser("poll-once", help="один цикл опроса Gitea и деплоя")
    poll_parser.add_argument("--config", required=True, help="private JSON конфигурации задания")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command == "deploy":
            result = deploy_exact(config, args.sha)
        else:
            result = poll_once(config)
    except DeployError as exc:
        print("отказ: %s%s" % (exc, (" (шаг: %s)" % exc.step) if exc.step else ""),
              file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
