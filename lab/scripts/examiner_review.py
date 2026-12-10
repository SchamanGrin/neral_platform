#!/usr/bin/env python3
"""Операторский просмотр сданного решения на ВМ в `review_running` (#49): SSH-туннель с loopback.

Не новый сервис и не candidate-вход: одна команда `open` запускает на `lab_ctl` доверенный `ssh -N`
до Caddy ВМ задания (тот же ключ, закреплённый host key и политика, что у доставки и туннеля входа)
с `LocalForward` только на `127.0.0.1:<port>`. Наружу ничего не открывается: экзаменатор достигает
loopback-порта единственным путём — своей операторской SSH-авторизацией на `lab_ctl`
(`ssh -N -L`). Страница задания, `/airflow`, `/bi` и `/clickhouse` — те же маршруты guest Caddy, что
были у кандидата; basic-auth проверяет Caddy ВМ (пароль — только из private файла контроллера).

Проверки до запуска ssh (любая ошибка — отказ без туннеля):

  сдача         `phase=review_running` и подтверждённая запись finish (`lab_lifecycle.finish_confirmed`);
  SHA           запущенная версия — сданная: `deployed_sha == submitted_sha` (`lab_lifecycle.sha_status`);
                при mismatch/отсутствии деплоя соответствие НЕ подтверждается и просмотр не открывается
                (исходники — из immutable снимка сдачи), материалы сдачи не меняются, redeploy нет;
  вход кандидата candidate-юниты туннеля/входа отсутствуют или остановлены СЕЙЧАС (`verify_closed`);
  адрес         актуальный адрес ВМ после resume — из state доверенного контроллера `yc_vm`
                (`YC_VM_STATE_DIR`), а не из A3-кэша, который review-start не обновляет;
  host key      pin — адрес этой ВМ из `assignment_state` (тот же pin, что проверяет установка входа);
                ssh сверяет ключ сервера с ним через `HostKeyAlias` (после resume адрес меняется, ключ
                на диске — нет): `StrictHostKeyChecking=yes`, TOFU и ssh-keyscan нет.

После запуска готовность проверяется по факту: loopback-порт открыт и гостевой Caddy через
туннель отвечает 401 без basic-auth. Запись туннеля (pid) пишется сразу после запуска, ДО готовности:
любой отказ после запуска — откат (процесс остановлен и дождан, запись убрана), иначе `close`/
`destroy` не найдут живой процесс. Повторный `open` при живом процессе отвечает `already_open`
только если этот туннель подтверждён сейчас (401 и актуальный адрес ВМ); живой, но не отвечающий
или идущий на прежний адрес (resume со сменой адреса) туннель закрывается и открывается заново.
`close` (и `destroy` в `lab_lifecycle.py`) останавливает процесс туннеля, сверяя его cmdline с путём
конфигурации этого задания (чужой pid с тем же номером не трогается); повтор безопасен, устаревшая
запись после перезагрузки убирается.

В stdout — только безопасный итог: порт, SHA, пути private файлов и команда подключения. Адрес ВМ,
ключи и пароль не печатаются.
"""

import argparse
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import archive_diagnostics  # noqa: E402  — запрет redirect для пробы через туннель
import deliver_solution  # noqa: E402  — проверенный endpoint/pin/ключ задания
import deploy_assignment  # noqa: E402  — конфигурация/lock/записи задания
import install_entry  # noqa: E402  — закрытый candidate-вход и политика ssh туннеля
import lab_lifecycle  # noqa: E402  — подтверждение сдачи, SHA и state контроллера

REVIEW_HOST_ALIAS = "lab-review"
DEFAULT_PORT = 18080
TUNNEL_CONFIG_NAME = "review-ssh_config"
TUNNEL_STATE_NAME = "review-tunnel.json"
BASIC_AUTH_USER = "candidate"            # lab/runtime/lab.sh init: LAB_BASIC_AUTH_USER
START_TIMEOUT = 60                       # resume ВМ уже выполнен; ssh + forward + первый ответ Caddy
STOP_TIMEOUT = 15
PROBE_TIMEOUT = 5
MAX_STDERR_BYTES = 8 * 1024
GUEST_UNAUTHORIZED = 401                 # guest Caddy без basic-auth: туннель доходит до ВМ


class ReviewError(Exception):
    """Отказ просмотра; текст безопасен для печати (без адреса ВМ, ключей и сырого вывода)."""

    def __init__(self, message, step=None):
        super().__init__(message)
        self.step = step


def _refuse(message, step):
    raise ReviewError(message, step=step)


def _catch(message, step):
    """Перевести отказ смежных доверенных модулей в шаг просмотра."""
    def handler(exc):
        raise ReviewError("%s: %s" % (message, exc), step=step) from None
    return handler


# --- SHA: сданный код и реально работающая версия

def require_sha_match(document):
    """Соответствие запущенной версии сданной подтверждено — только при `deployed_sha == submitted_sha`.

    mismatch и отсутствие успешного деплоя — явный отказ подтвердить соответствие: просмотр
    запущенной среды не выдаётся за просмотр сданного решения.
    """
    sha = lab_lifecycle.sha_status(document)
    if sha["status"] == lab_lifecycle.SHA_MATCH:
        return sha
    if sha["status"] == lab_lifecycle.SHA_NOT_DEPLOYED:
        _refuse("успешного деплоя нет: на ВМ нет развёрнутого решения, просмотр не открывается "
                "(сдан %s; исходники — в immutable снимке сдачи)"
                % sha["submitted_sha"][:12], step="sha")
    _refuse("соответствие запущенной версии и сдачи НЕ подтверждено: развёрнут %s, сдан %s. "
            "Просмотр не открывается: запущенная среда — не сданная версия; исходники — в immutable "
            "снимке сдачи. Автоматический redeploy после сдачи не выполняется"
            % (sha["deployed_sha"][:12], sha["submitted_sha"][:12]), step="sha")


# --- файлы туннеля в private каталоге задания (0700/0600, тот же владелец, что state деплоя)

def _assignment_dir(config):
    """Private каталог записей задания (тот же, что lifecycle/деплой: 0700, тот же владелец)."""
    return deploy_assignment._assignment_dir(config)


def _tunnel_config_path(config):
    return os.path.join(_assignment_dir(config), TUNNEL_CONFIG_NAME)


def _write_private_file(path, raw):
    """Атомарная запись 0600 (как `_write_private_json` деплоя); symlink на месте не преследуется."""
    temp = path + ".tmp.%d" % os.getpid()
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600)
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
        _refuse("конфигурация туннеля не сохраняется", step="state")


def read_tunnel_state(config):
    """Запись туннеля (None — туннеля нет); чужая/небезопасная/повреждённая — отказ."""
    path = os.path.join(_assignment_dir(config), TUNNEL_STATE_NAME)
    if not os.path.lexists(path):
        return None
    try:
        raw = deliver_solution._read_private_file(path, "запись туннеля просмотра", 64 * 1024)
        document = json.loads(raw.decode("utf-8"))
    except (deliver_solution.DeliveryError, UnicodeDecodeError, ValueError):
        _refuse("запись туннеля просмотра небезопасна или повреждена", step="state")
    if not isinstance(document, dict) or document.get("assignment_id") != config.assignment_id or \
            isinstance(document.get("pid"), bool) or not isinstance(document.get("pid"), int) or \
            document["pid"] <= 0:
        _refuse("запись туннеля просмотра относится к другому заданию или повреждена", step="state")
    return document


def _remove_tunnel_state(config):
    try:
        os.unlink(os.path.join(_assignment_dir(config), TUNNEL_STATE_NAME))
    except FileNotFoundError:
        pass
    except OSError:
        _refuse("запись туннеля просмотра не удаляется", step="state")


def _refuse_after_launch(process, config, message, step):
    """Отказ ПОСЛЕ запуска ssh — откат: процесс остановлен и дождан (`process=None` — ssh уже
    завершился), запись туннеля убрана. Без отката `close`/`destroy` не найдут живой процесс.
    Неудача удаления записи добавляется к причине отказа, а не заменяет и не скрывается."""
    if process is not None:
        process.kill()
        try:
            process.wait(timeout=STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            # Процесс пережил SIGKILL: запись не убираем — `close`/`destroy` найдут его по pid.
            _refuse("%s; процесс туннеля не остановился после kill — запись сохранена, выполните "
                    "close" % message, step="tunnel")
    try:
        _remove_tunnel_state(config)
    except ReviewError as cleanup:
        message = "%s; %s" % (message, cleanup)
    _refuse(message, step=step)


def _process_arguments(pid):
    """argv процесса по `/proc` (Linux); пусто — процесса нет или это zombie."""
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as handle:
            raw = handle.read(64 * 1024)
    except OSError:
        return []
    return [part for part in raw.decode("utf-8", "replace").split("\x00") if part]


def _tunnel_alive(state, config):
    """Процесс из записи — именно ssh-туннель ЭТОГО задания: argv содержит `-N` и путь его
    конфигурации. Pid мог быть выдан другому процессу — его не трогаем."""
    arguments = _process_arguments(state["pid"])
    return "-N" in arguments and _tunnel_config_path(config) in arguments


def stop_tunnel(config):
    """Остановить операторский туннель просмотра. Вызывать под lock-ом задания. Повтор безопасен:
    записи нет или процесс уже закончился (перезагрузка `lab_ctl`) — запись убирается, без сигналов."""
    state = read_tunnel_state(config)
    if state is None:
        return {"status": "closed", "was_open": False}
    if not _tunnel_alive(state, config):
        _remove_tunnel_state(config)
        return {"status": "closed", "was_open": False, "stale": True}
    deadline = time.monotonic() + STOP_TIMEOUT
    try:
        os.kill(state["pid"], signal.SIGTERM)
        while _tunnel_alive(state, config) and time.monotonic() < deadline:
            time.sleep(0.1)
        if _tunnel_alive(state, config):
            os.kill(state["pid"], signal.SIGKILL)
            deadline = time.monotonic() + STOP_TIMEOUT
            while _tunnel_alive(state, config) and time.monotonic() < deadline:
                time.sleep(0.1)
    except OSError:
        pass
    if _tunnel_alive(state, config):
        _refuse("операторский туннель просмотра не остановился", step="tunnel")
    _remove_tunnel_state(config)
    return {"status": "closed", "was_open": True}


def _tunnel_confirmed(state, endpoint, port_in_use, probe):
    """Живой ssh — ещё не готовый доступ: после обрыва/остановки ВМ процесс остаётся живым, а порт
    не отвечает; после resume со сменой адреса туннель идёт на прежний адрес. Подтверждение — Caddy
    ВМ отвечает 401 через ЭТОТ туннель сейчас и записанный при запуске адрес (`endpoint`) равен
    актуальному адресу ВМ (`endpoint` из state контроллера). Иначе — False: туннель закрывается и
    открывается заново, а не выдаётся за готовый."""
    port = state.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535 or \
            not port_in_use(port) or probe(port) != GUEST_UNAUTHORIZED:
        return False
    return state.get("endpoint") == endpoint


# --- проверки до запуска ssh

def current_endpoint(config, yc_state_dir=None):
    """Актуальный адрес ВМ после resume — из state доверенного контроллера (`yc_vm.py review-start`
    пишет его туда). A3-кэш задания не обновляется и адресом не служит. Не `review_running`/не ready,
    чужой или небезопасный state — отказ."""
    try:
        state = lab_lifecycle.read_yc_state(config.assignment_id, yc_state_dir)
    except lab_lifecycle.LifecycleError as exc:
        _refuse("state доверенного контроллера не подтверждён: %s" % exc, step="address")
    if state.get("phase") != lab_lifecycle.PHASE_REVIEW or state.get("status") != "ready":
        _refuse("ВМ не в состоянии review_running/ready по state контроллера: запустите review-start",
                step="address")
    try:
        return deliver_solution._validate_endpoint(state.get("public_ip"))
    except deliver_solution.DeliveryError:
        _refuse("в state контроллера нет актуального literal-адреса ВМ", step="address")


def pinned_host(config):
    """Адрес, за которым закреплён host key этой ВМ: `assignment_state` задания (тот же pin, что
    проверяет установка входа). Нет pin — отказ до запуска ssh."""
    try:
        pinned = deliver_solution.load_assignment_endpoint(config.assignment_state,
                                                           config.assignment_id)
        deliver_solution.require_pinned_host_key(config.known_hosts, pinned)
    except deliver_solution.DeliveryError as exc:
        _refuse("закреплённый host key задания не подтверждён: %s" % exc, step="host_key")
    return pinned


# --- запуск

def _launch(command, env, stderr):
    try:
        return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=stderr, env=env, start_new_session=True)
    except OSError:
        _refuse("ssh операторского туннеля не запустился", step="tunnel")


def _port_in_use(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _probe(port):
    """Статус HTTP гостевого Caddy через туннель (тело недоверенное — не читается)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         archive_diagnostics._NoRedirect())
    try:
        with opener.open("http://127.0.0.1:%d/" % port, timeout=PROBE_TIMEOUT) as response:
            return response.status
    except urllib.error.HTTPError as error:
        error.close()
        return error.code
    except (OSError, ValueError, http.client.HTTPException):
        return None


def _failure(stderr, code):
    try:
        stderr.seek(0)
        text = stderr.read(MAX_STDERR_BYTES).decode("utf-8", "replace").lower()
    except (OSError, ValueError):
        text = ""
    if "host key verification failed" in text or "host identification has changed" in text or \
            "host key is known" in text:
        return "ключ ВМ не совпал с закреплённым pin — туннель не открыт"
    if "permission denied" in text:
        return "SSH-авторизация ключом задания не прошла"
    if "forwarding failed" in text or "address already in use" in text:
        return "loopback-порт на lab_ctl занят"
    if "timed out" in text or "no route to host" in text or "connection refused" in text:
        return "ВМ недоступна по SSH с lab_ctl"
    return "ssh завершился с кодом %d" % code


def open_review(config, yc_state_dir=None, port=DEFAULT_PORT, launch=None, probe=None,
                port_in_use=None):
    """Открыть операторский туннель просмотра и подтвердить готовность; вернуть безопасный итог.

    Повтор при живом туннеле — `already_open` без второго процесса, только если этот туннель
    подтверждён сейчас (`_tunnel_confirmed`); иначе он закрывается и открывается заново. Все
    проверки идут под lock-ом задания (тем же, что lifecycle/деплой), поэтому `destroy` не
    переплетается с открытием.
    """
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        _refuse("порт туннеля должен быть целым из 1024–65535", step="port")
    launch = launch or _launch
    probe = probe or _probe
    port_in_use = port_in_use or _port_in_use
    fd = deploy_assignment.try_lock(config)
    if fd is None:
        _refuse("по заданию уже идёт деплой/сдача/удаление — повторите", step="lock")
    try:
        document = deploy_assignment.read_lifecycle(config)
        if document is None or document.get("frozen") is not True:
            _refuse("задание ещё не сдано (finish не выполнялся)", step="review")
        if document.get("phase") != lab_lifecycle.PHASE_REVIEW or \
                not lab_lifecycle.finish_confirmed(document):
            _refuse("просмотр доступен только в фазе review_running после review-start",
                    step="review")
        sha = require_sha_match(document)
        try:
            entry = install_entry.verify_closed(config.assignment_id)
        except install_entry.EntryError as exc:
            _refuse(str(exc), step="entry")
        existing = read_tunnel_state(config)
        if existing is not None:
            # Отказ проверки адреса здесь оставляет существующий туннель и запись на месте: их найдёт
            # `close`. already_open — только для подтверждённого сейчас туннеля.
            if _tunnel_alive(existing, config) and _tunnel_confirmed(
                    existing, current_endpoint(config, yc_state_dir), port_in_use, probe):
                return _result(config, document, sha, existing["port"], entry,
                               status="already_open")
            # Живой процесс — ещё не готовый доступ (обрыв/остановка ВМ, resume со сменой адреса):
            # закрывается контролируемо и ниже открывается заново. Процесс закончился (перезагрузка
            # lab_ctl) — запись устарела и убирается той же `stop_tunnel`.
            stop_tunnel(config)
        if port_in_use(port):
            _refuse("loopback-порт %d на lab_ctl уже слушается: укажите другой --port" % port,
                    step="port")
        endpoint = current_endpoint(config, yc_state_dir)
        pinned = pinned_host(config)
        try:
            deliver_solution._require_private_file(config.ssh_key, "ssh-ключ")
        except deliver_solution.DeliveryError as exc:
            _refuse(str(exc), step="key")
        ssh_binary = shutil.which("ssh")
        if not ssh_binary:
            _refuse("системный ssh не найден", step="tunnel")
        config_path = _tunnel_config_path(config)
        _write_private_file(config_path, install_entry.render_ssh_config(
            config, endpoint, listen_port=port, host_alias=REVIEW_HOST_ALIAS,
            host_key_alias=pinned).encode("utf-8"))
        with tempfile.TemporaryFile() as stderr:
            process = launch([ssh_binary, "-F", config_path, "-N", REVIEW_HOST_ALIAS],
                             {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"},
                             stderr)
            # PID — сразу после запуска, ДО готовности: отказ/обрыв между запуском и записью оставил
            # бы живой ssh, который close/destroy не найдут. Каждый отказ после запуска — откат.
            try:
                deploy_assignment._write_private_json(config, TUNNEL_STATE_NAME, {
                    "assignment_id": config.assignment_id, "pid": process.pid, "port": port,
                    "endpoint": endpoint,
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            except deploy_assignment.DeployError as exc:
                _refuse_after_launch(process, config, str(exc), exc.step or "state")
            deadline = time.monotonic() + START_TIMEOUT
            ready = False
            while not ready and time.monotonic() < deadline:
                code = process.poll()
                if code is not None:
                    _refuse_after_launch(None, config, _failure(stderr, code), "tunnel")
                if not port_in_use(port):
                    time.sleep(0.25)
                    continue
                if probe(port) == GUEST_UNAUTHORIZED:
                    ready = True
                else:
                    time.sleep(0.25)
            if not ready:
                _refuse_after_launch(process, config, "туннель не подтвердил готовность за %d с "
                                       "(порт или ответ Caddy ВМ)" % START_TIMEOUT, "tunnel")
        return _result(config, document, sha, port, entry, status="open")
    except deploy_assignment.DeployError as exc:
        raise ReviewError(str(exc), step=exc.step or "state") from None
    finally:
        lab_lifecycle._unlock(fd)


def _result(config, document, sha, port, entry, status):
    base = "http://127.0.0.1:%d" % port
    snapshot = ((document.get("steps") or {}).get("snapshot") or {}).get("destination")
    try:
        credentials = archive_diagnostics.load_credentials(config.diagnostics_credentials)
        password_file = credentials.password_file
    except archive_diagnostics.ArchiveError:
        password_file = None
    return {
        "status": status,
        "assignment_id": config.assignment_id,
        "port": port,
        "urls": {"page": base + "/", "airflow": base + "/airflow/", "bi": base + "/bi/",
                 "clickhouse": base + "/clickhouse/"},
        "sha": sha,
        "candidate_entry": entry.get("status"),
        "basic_auth_user": BASIC_AUTH_USER,
        "password_file": password_file,
        "submission_snapshot": snapshot,
        "connect": "ssh -N -L 18080:127.0.0.1:%d <оператор>@lab-ctl" % port,
    }


def close_review(config):
    """Остановить туннель просмотра; повтор безопасен."""
    fd = deploy_assignment.try_lock(config)
    if fd is None:
        _refuse("по заданию уже идёт деплой/сдача/удаление — повторите", step="lock")
    try:
        return stop_tunnel(config)
    except deploy_assignment.DeployError as exc:
        raise ReviewError(str(exc), step=exc.step or "state") from None
    finally:
        lab_lifecycle._unlock(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="examiner_review.py",
        description="Операторский просмотр сданного решения на ВМ в review_running: туннель с "
                    "loopback на lab_ctl (#49); экзаменатор подключается своей SSH-авторизацией.")
    parser.add_argument("command", choices=("open", "close"))
    parser.add_argument("--deploy-config", required=True,
                        help="private JSON автодеплоя задания (пути/state, без секретов)")
    parser.add_argument("--yc-state-dir", default=None,
                        help="state доверенного контроллера yc_vm (по умолчанию YC_VM_STATE_DIR)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="loopback-порт туннеля на lab_ctl (по умолчанию %d)" % DEFAULT_PORT)
    args = parser.parse_args(argv)
    try:
        config = deploy_assignment.load_config(args.deploy_config)
        if args.command == "open":
            result = open_review(config, yc_state_dir=args.yc_state_dir, port=args.port)
        else:
            result = close_review(config)
    except (ReviewError, lab_lifecycle.LifecycleError, deploy_assignment.DeployError) as exc:
        print("отказ: %s%s" % (exc, (" (шаг: %s)" % exc.step) if getattr(exc, "step", None) else ""),
              file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
