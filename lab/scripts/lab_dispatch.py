#!/usr/bin/env python3
"""Платформенный entrypoint активации на ВМ задания (neral_platform#11, #37 блок 2b).

Вызывает `lab_ctl` по ssh через `sudo -n` (drop-in `install_runtime.py` разрешает ровно
`python3 -I /opt/neral/lab/scripts/lab_dispatch.py deploy`, без wildcard и лишних аргументов).
Один вызов — одна попытка точного деплоя уже доставленного release:

1. активация release `<release-root>/<assignment>/<sha>` принятым `activate_solution.activate_release`
   (явные компоненты задания: для аналитического шаблона это `bi`; `dags`/`dbt` — только если
   задание их выбрало);
2. обновление статической страницы задания тем же `render_page`, по state активации
   (`<state-dir>/<assignment>/deploy.json`): `attempted_sha`, `deployed_sha`, статус и шаг.

Вход — только stdin: один JSON-документ `assignment_id`, `sha`, `components`, `page`. `page` —
allowlist данных страницы (`assignment`, `user`, `password`, `gitea_url`, `task`), которые нельзя
взять на ВМ: state Gitea с admin-доступом и кандидатским комплексом остаётся на `lab_ctl`.
Ключи вне allowlist, чужой assignment/SHA и управляющие символы — отказ до любой мутации.

Пути платформенного layout фиксированы (те же, что у `install_runtime.py`/`lab.sh`): release root
`/srv/lab/solutions`, runtime `/opt/neral/lab/runtime`, его state `<runtime>/state`, state активации
`/srv/lab/deploy-state`, каталог страницы `<runtime>/state/page`. Из репозитория кандидата пути и
коды не берутся; `paths` существует только для локальных тестов, production-вызов его не задаёт.

Итог — один JSON-ack (`status`, `assignment_id`, `sha`, `attempted_sha`, `deployed_sha`, `step`,
`page`) в stdout: `status=failed` — известный отказ активации (state активации уже записан), код
выхода 0; ненулевой код означает, что попытка не выполнялась или её состояние неизвестно. Сырой
stderr дочерних процессов и значения секретов наружу не идут: только безопасный шаг.
"""

import argparse
import json
import os
import stat
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import activate_solution  # noqa: E402  — принятая активация доставленного release
import render_page  # noqa: E402  — единственный рендерер страницы задания

RUNTIME_ROOT = "/opt/neral/lab/runtime"
RELEASE_ROOT = activate_solution.RELEASE_ROOT
DEPLOY_STATE_ROOT = "/srv/lab/deploy-state"
COMPONENTS = activate_solution.COMPONENTS
DOCUMENT_FIELDS = frozenset({"assignment_id", "sha", "components", "page"})
PAGE_FIELDS = frozenset({"assignment", "user", "password", "gitea_url", "task"})
MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_CREDENTIAL_CHARS = 512
MAX_USER_CHARS = 64
MAX_STATE_BYTES = 64 * 1024


class DispatchError(Exception):
    """Отказ entrypoint-а; текст безопасен для печати (без секретов и путей окружения)."""

    def __init__(self, message, step=None):
        super().__init__(message)
        self.step = step


class Paths:
    """Пути платформенного layout ВМ; локальные тесты передают свои через `main(paths=...)`."""

    def __init__(self, release_root=RELEASE_ROOT, runtime_dir=RUNTIME_ROOT, lab_state=None,
                 state_dir=DEPLOY_STATE_ROOT, page_dir=None):
        self.release_root = release_root
        self.runtime_dir = runtime_dir
        self.lab_state = lab_state or os.path.join(runtime_dir, "state")
        self.state_dir = state_dir
        self.page_dir = page_dir or os.path.join(self.lab_state, "page")


def _no_duplicates(pairs):
    document = {}
    for key, value in pairs:
        if key in document:
            raise DispatchError("повторяющийся ключ в документе деплоя")
        document[key] = value
    return document


def read_document(stream):
    """Прочитать документ деплоя из stdin; больше `MAX_DOCUMENT_BYTES` — отказ."""
    raw = stream.read(MAX_DOCUMENT_BYTES + 1)
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise DispatchError("документ деплоя больше предела")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise DispatchError("документ деплоя не разобран (ожидается JSON)")


def _require_text(value, label, limit):
    if not isinstance(value, str) or not value or len(value) > limit:
        raise DispatchError("недопустимое поле документа деплоя: %s" % label)
    if any(character in value for character in "\r\n\t\x00"):
        raise DispatchError("управляющие символы в поле документа деплоя: %s" % label)
    return value


def validate_document(document):
    """Проверить документ задания: allowlist полей, идентификаторы, явные компоненты, поля страницы."""
    if not isinstance(document, dict) or set(document) != DOCUMENT_FIELDS:
        raise DispatchError("документ деплоя не соответствует формату")
    assignment_id = document["assignment_id"]
    if not isinstance(assignment_id, str) or not activate_solution.ASSIGNMENT_RE.fullmatch(
            assignment_id):
        raise DispatchError("неверный assignment id в документе деплоя")
    sha = document["sha"]
    if not isinstance(sha, str) or not activate_solution.SHA_RE.fullmatch(sha):
        raise DispatchError("неверный sha в документе деплоя")
    components = document["components"]
    if not isinstance(components, list) or not components or \
            not all(isinstance(item, str) for item in components):
        raise DispatchError("неверный список компонентов в документе деплоя")
    for component in components:
        if component not in COMPONENTS:
            raise DispatchError("неизвестный компонент деплоя: %s" % component)
    if len(set(components)) != len(components):
        raise DispatchError("компонент указан дважды в документе деплоя")
    page = document["page"]
    if not isinstance(page, dict) or set(page) != PAGE_FIELDS:
        raise DispatchError("документ страницы не соответствует формату")
    if page["assignment"] != assignment_id:
        raise DispatchError("документ страницы относится к другому заданию")
    _require_text(page["user"], "user", MAX_USER_CHARS)
    _require_text(page["password"], "password", MAX_CREDENTIAL_CHARS)
    _require_text(page["gitea_url"], "gitea_url", MAX_CREDENTIAL_CHARS)
    if not isinstance(page["task"], str) or len(page["task"]) > render_page.MAX_TASK_BYTES:
        raise DispatchError("текст задания в документе страницы недопустим")
    try:
        render_page.repo_url(page["gitea_url"], assignment_id)
    except render_page.Refused:
        raise DispatchError("недопустимый адрес Gitea в документе страницы")
    return assignment_id, sha, list(components), page


def _deploy_state_path(paths, assignment_id):
    return os.path.join(paths.state_dir, assignment_id, "deploy.json")


def read_deploy_state(path):
    """Поля state активации для ack/страницы; нет/повреждён файл — минимальный набор."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or \
            info.st_size > MAX_STATE_BYTES:
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_STATE_BYTES + 1)
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _state_value(state, field, expected_type):
    value = (state or {}).get(field)
    return value if isinstance(value, expected_type) and not isinstance(value, bool) else None


def deploy(document, paths=None):
    """Активировать release из документа и обновить страницу; вернуть проверяемый ack."""
    paths = paths or Paths()
    assignment_id, sha, components, page = validate_document(document)
    state_path = _deploy_state_path(paths, assignment_id)
    try:
        activate_solution.activate_release(assignment_id, sha, paths.release_root,
                                           paths.runtime_dir, paths.lab_state, paths.state_dir,
                                           components)
        status, step = "deployed", "done"
    except activate_solution.ActivationError as exc:
        status, step = "failed", exc.step or "activation"
    except Exception as exc:  # состояние писала активация; наружу уходит только тип
        raise DispatchError("внутренняя ошибка активации (%s)"
                            % exc.__class__.__name__, step="internal")
    state = read_deploy_state(state_path)
    attempted_sha = _state_value(state, "attempted_sha", str) or sha
    deployed_sha = _state_value(state, "deployed_sha", str)
    step = _state_value(state, "step", str) or step
    page_status = "written"
    try:
        render_page.render_candidate_page(
            paths.lab_state,
            {"assignment": page["assignment"], "user": page["user"],
             "password": page["password"]},
            page["gitea_url"], page["task"], state_path, paths.page_dir)
    except render_page.Refused:
        page_status = "failed"
    return {
        "status": status,
        "assignment_id": assignment_id,
        "sha": sha,
        "attempted_sha": attempted_sha,
        "deployed_sha": deployed_sha,
        "step": step,
        "page": page_status,
    }


def main(argv=None, paths=None, stdin=None, stdout=None):
    parser = argparse.ArgumentParser(
        prog="lab_dispatch.py",
        description="Активация доставленного release задания и обновление страницы (ВМ задания).")
    parser.add_argument("command", choices=("deploy",),
                        help="deploy: активировать release из stdin и обновить страницу")
    args = parser.parse_args(argv)
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout
    try:
        document = read_document(stdin)
        result = deploy(document, paths)
    except DispatchError as exc:
        print("отказ: %s%s" % (exc, (" (шаг: %s)" % exc.step) if exc.step else ""),
              file=sys.stderr)
        return 2
    stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
    stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
