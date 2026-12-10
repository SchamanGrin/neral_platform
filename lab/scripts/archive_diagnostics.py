#!/usr/bin/env python3
"""Immutable архив очищенного диагностического поколения задания вне ВМ (#45, C1b).

После фиксации `submitted_sha` и снимка кода, но ДО любых stop/revoke/close_entry, доверенный
`lab_ctl` читает ОДНО доступное поколение очищенной диагностики с существующего HTTPS basic-auth
входа задания и сохраняет его как данные — без исполнения команд внутри ВМ.

  latest `manifest.json` (один раз) → immutable `<generation>-manifest.json` того же поколения
  → страницы только тех имён, что перечислены в этом manifest.

Refresh на ВМ во время скачивания не меняет выбранное поколение: продолжение идёт по
неизменяемому manifest. Это НЕ дамп ClickHouse/таблиц/всех runtime-файлов и НЕ гарантия полных
логов: в архив попадает ровно то, что collector уже очистил и опубликовал, со своими
`collected_at`/`stale`/статусами источников/`gap`/`limits`. Записи активации несут собственный
атрибут attempted SHA; архив привязывает `assignment`/`submitted_sha` к архиву в целом и НЕ
приписывает Docker stdout сданному SHA.

Источник недоверенный: строго фиксированные имена, лимиты manifest/страниц/суммарного объёма и
числа файлов, отсутствие redirects/proxy, HTTPS с явным CA, никаких путей из payload. Текст
страниц не рендерится и не исполняется. Уже известные контроллеру значения (пароль входа — всегда,
реквизиты кандидата из state Gitea) повторно исключаются из сохраняемых данных — и в значениях,
и в ключах объектов, которые источник мог отразить; произвольные неизвестные секреты не
гарантированы.

Архив: `<parent>/<assignment_id>/<generation>/` (0700), файлы 0600, публикация атомарным
`renameat2(RENAME_NOREPLACE)`. Существующий архив того же поколения принимается только после
реальной сверки manifest и каждого файла с полученными байтами; чужой/повреждённый — отказ без
перезаписи. В lifecycle возвращается только ссылка и сводные данные, без содержимого.

Повтор сдачи по уже зафиксированной в lifecycle ссылке идёт без сети: `verify_local_reference`
сверяет локальный archive manifest с frozen digest, а файлы — со списком/size/sha256 из него в
тех же лимитах. Поколение при этом не подменяется.

Архивы автоматически не удаляются: накопление в `output_parent` ограничивается только ручной
уборкой оператора, общий disk bound не реализован.
"""

import argparse
import base64
import ctypes
import datetime as dt
import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import stat
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import gitea_api  # noqa: E402  — единый шаблон assignment id

ASSIGNMENT_RE = gitea_api.ASSIGNMENT_RE
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
GENERATION_RE = re.compile(r"[0-9a-f]{32}\Z")
# Ровно формы, которые отдаёт Caddyfile ВМ (`@diagnostic_artifact`): latest manifest,
# immutable manifest поколения и именованные страницы поколения.
PAGE_NAME_RE = re.compile(r"[0-9a-f]{32}-[a-z-]+-[0-9]+\.json\Z")
GENERATION_MANIFEST_RE = re.compile(r"([0-9a-f]{32})-manifest\.json\Z")
SOURCES = ("airflow-scheduler", "airflow-webserver", "clickhouse", "bi", "airflow-task",
           "clickhouse-query", "bi-build", "deploy", "controller-delivery")
SOURCE_STATUSES = ("ok", "unavailable", "failed", "oversized")
# Единственный источник, чья недоступность объявлена collector-ом заранее и не является сбоем.
KNOWN_UNAVAILABLE = "controller-delivery"
MANIFEST_NAME = "manifest.json"
ARCHIVE_MANIFEST_NAME = "archive-manifest.json"
STAGING_PREFIX = ".staging-"
PRIVATE_MODE = 0o700
FILE_MODE = 0o600
# Лимиты не выше возможностей publisher-а: превышение — явный отказ шага, не частичный успех.
MANIFEST_LIMIT = 4 * 1024 * 1024        # как MANIFEST_LIMIT клиента
PAGE_LIMIT = 256 * 1024                 # как HTTP_PAGE_LIMIT publisher-а
MAX_PAGES_PER_SOURCE = 1024
MAX_FILES = 512
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_MANIFEST_BYTES = 4 * 1024 * 1024
CREDENTIALS_LIMIT = 4096
PASSWORD_LIMIT = 4096
TIMEOUT = 30
RETRY_ATTEMPTS = 3
_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_LIBC = None


class ArchiveError(Exception):
    """Отказ архивирования; текст безопасен для печати (без адресов, тел ответов и секретов)."""

    def __init__(self, message, category="refused"):
        super().__init__(message)
        self.category = category


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ArchiveError("redirect refused", "redirect")


def _unique_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ArchiveError("duplicate JSON key", "format")
        values[key] = value
    return values


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _parse_stamp(value):
    try:
        stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(dt.timezone.utc)


def _load_json(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique_object)
    except ArchiveError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        raise ArchiveError("ответ не является корректным JSON", "format") from None


def _private_bytes(path, limit, label):
    """Обычный файл 0600 нашего uid, не symlink/hardlink; больше предела — отказ."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ArchiveError("%s не читается" % label, "config") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != FILE_MODE or info.st_nlink != 1):
            raise ArchiveError("%s должен быть обычным файлом 0600 нашего пользователя без ссылок"
                               % label, "config")
        try:
            data = handle.read(limit + 1)
        except OSError:
            raise ArchiveError("%s не читается" % label, "config") from None
    if len(data) > limit:
        raise ArchiveError("%s больше предела" % label, "config")
    return data


class Credentials:
    """Доверенная конфигурация источника диагностики: HTTPS origin входа задания, явный CA и путь
    к файлу пароля basic-auth. Пароль страницы генерируется на ВМ (`lab.sh init`) и передаётся
    кандидату владельцем (ADR-029), поэтому lab_ctl получает его только из своего private файла."""

    def __init__(self, origin, ca_file, password_file):
        # Инварианты проверяются при создании: объект с «пустым» путём пароля отказывает явно (config),
        # а не падает TypeError внутри первого сетевого вызова.
        self.origin = _validate_origin(origin)
        self.ca_file = ca_file
        self.password_file = _validate_path(password_file, "password_file")

    def password(self):
        try:
            value = _private_bytes(self.password_file, PASSWORD_LIMIT, "файл пароля входа") \
                .decode("utf-8").strip()
        except UnicodeDecodeError:
            raise ArchiveError("файл пароля входа не является UTF-8", "config") from None
        if not value or any(ord(c) < 33 or ord(c) == 127 for c in value):
            raise ArchiveError("файл пароля входа пуст или содержит управляющие символы", "config")
        return value


def _validate_origin(value):
    """`https://host[:port]` без path/userinfo/query/fragment — тот же контракт, что у candidate
    bootstrap: credentials в URL и адреса с неоднозначностями не принимаются."""
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 33 for c in value) \
            or "\\" in value:
        raise ArchiveError("origin входа задания должен быть https://host[:port] без path/credentials",
                           "config")
    try:
        parsed = urllib.parse.urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise ArchiveError("origin входа задания не разбирается", "config") from None
    if (parsed.scheme != "https" or not host or port == 0 or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/") or parsed.query
            or parsed.fragment):
        raise ArchiveError("origin входа задания должен быть https://host[:port] без path/credentials",
                           "config")
    if ":" in host:
        netloc = "[%s]" % host
    elif re.fullmatch(r"[A-Za-z0-9.-]+", host):
        netloc = host
    else:
        raise ArchiveError("origin входа задания: неоднозначный host", "config")
    if port is not None:
        if not 1 <= port <= 65535:
            raise ArchiveError("origin входа задания: неверный порт", "config")
        netloc += ":%d" % port
    return "https://" + netloc


def _validate_path(value, label):
    if (not isinstance(value, str) or not value.startswith("/") or "\x00" in value
            or any(ord(c) < 33 for c in value)):
        raise ArchiveError("%s должен быть абсолютным путём" % label, "config")
    return value


def load_credentials(path):
    """Private JSON 0600 нашего uid: ровно `origin`, `ca_file`, `password_file`. Значение пароля в
    конфиге не принимается — только путь к отдельному private файлу."""
    document = _load_json(_private_bytes(path, CREDENTIALS_LIMIT,
                                         "конфигурация источника диагностики").decode("utf-8"))
    if not isinstance(document, dict) or set(document) != {"origin", "ca_file", "password_file"}:
        raise ArchiveError("конфигурация источника диагностики не соответствует формату", "config")
    origin = _validate_origin(document["origin"])
    ca_file = _validate_path(document["ca_file"], "ca_file")
    if not os.path.isfile(ca_file):
        raise ArchiveError("ca_file не найден", "config")
    return Credentials(origin, os.path.realpath(ca_file), document["password_file"])


class Transport:
    """Один HTTPS GET к входу задания: basic-auth из файла пароля, без redirect и proxy, TLS
    проверяется системным trust store плюс явный CA. Тело ограничено ДО чтения в память."""

    def __init__(self, opener_factory=None):
        # Тесты подменяют только сетевую границу; production строит настоящий opener.
        self._opener_factory = opener_factory

    def get(self, origin, name, password, ca_file, limit):
        request = urllib.request.Request(
            origin + "/diagnostics/" + name,
            headers={"Authorization": "Basic "
                     + base64.b64encode(("candidate:" + password).encode()).decode(),
                     "Accept": "application/json"})
        try:
            if self._opener_factory is not None:
                opener = self._opener_factory()
            else:
                context = ssl.create_default_context(cafile=ca_file)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                     _NoRedirect(),
                                                     urllib.request.HTTPSHandler(context=context))
            with opener.open(request, timeout=TIMEOUT) as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise ArchiveError("неожиданный ответ диагностики", "response")
                raw = response.read(limit + 1)
        except ArchiveError:
            raise
        except urllib.error.HTTPError as error:
            raise ArchiveError("auth/expiry failure" if error.code in (401, 403)
                               else "snapshot unavailable or generation expired",
                               "auth" if error.code in (401, 403) else "http") from None
        except (OSError, ValueError, UnicodeError, RecursionError, http.client.HTTPException):
            raise ArchiveError("network/TLS failure", "network-tls") from None
        if len(raw) > limit:
            raise ArchiveError("response oversized", "oversized")
        return raw

    def json(self, origin, name, password, ca_file, limit):
        return _load_json(self.get(origin, name, password, ca_file, limit))


def redact_text(text, secrets):
    """Повторное исключение заранее известных контроллеру значений (пароль входа, реквизиты
    кандидата). Произвольные неизвестные секреты не гарантируются — это заявлено в manifest."""
    for value in secrets:
        text = text.replace(value, "[REDACTED]")
    return text


def redact_data(value, secrets):
    """Рекурсивное повторное исключение известных значений в разобранных данных страницы."""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, list):
        return [redact_data(item, secrets) for item in value]
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            # Источник может отразить известное значение и в ключе объекта.
            key = redact_text(key, secrets)
            if key in cleaned:
                # Слияние двух разных ключей молча теряло бы данные.
                raise ArchiveError("повторная очистка ключей приводит к коллизии", "format")
            cleaned[key] = redact_data(item, secrets)
        return cleaned
    return value


def _require_identity_preserved(before, after):
    """Очистка не должна менять идентификаторы, по которым строится путь архива."""
    if before.get("generation") != after.get("generation"):
        raise ArchiveError("очистка изменила generation manifest", "format")
    for name in SOURCES:
        if (before["sources"][name].get("pages") or []) != (after["sources"][name].get("pages") or []):
            raise ArchiveError("очистка изменила имена страниц", "format")


def validate_manifest(manifest, assignment, generation=None):
    """Схема manifest поколения: assignment/generation/время/источники/страницы по allowlist.
    Имена страниц принимаются только фиксированной формы; никаких иных путей нет."""
    if not isinstance(manifest, dict) or manifest.get("assignment") != assignment:
        raise ArchiveError("manifest относится к другому заданию или не является объектом", "format")
    value = manifest.get("generation")
    if not isinstance(value, str) or not GENERATION_RE.fullmatch(value):
        raise ArchiveError("manifest: недопустимый generation", "format")
    if generation is not None and value != generation:
        raise ArchiveError("manifest поколения не совпадает с запрошенным", "format")
    collected = _parse_stamp(manifest.get("collected_at"))
    if collected is None:
        raise ArchiveError("manifest: недопустимое collected_at", "format")
    if manifest.get("untrusted") is not True:
        # publisher всегда помечает поколения недоверенными; иначе это не его manifest
        raise ArchiveError("manifest не помечен недоверенным", "format")
    stale_after = manifest.get("stale_after_seconds")
    if isinstance(stale_after, bool) or not isinstance(stale_after, int) or stale_after <= 0:
        raise ArchiveError("manifest: недопустимое stale_after_seconds", "format")
    sources = manifest.get("sources")
    if not isinstance(sources, dict) or set(sources) != set(SOURCES):
        raise ArchiveError("manifest: недопустимый набор источников", "format")
    pages = 0
    for name, source in sources.items():
        if not isinstance(source, dict) or source.get("status") not in SOURCE_STATUSES:
            raise ArchiveError("manifest: недопустимый статус источника", "format")
        names = source.get("pages")
        if not isinstance(names, list) or len(names) > MAX_PAGES_PER_SOURCE:
            raise ArchiveError("manifest: недопустимый список страниц источника", "format")
        for number, page in enumerate(names):
            if not isinstance(page, str) or page != "%s-%s-%d.json" % (value, name, number):
                raise ArchiveError("manifest: имя страницы вне allowlist", "format")
        if source["status"] != "ok" and names:
            raise ArchiveError("manifest: не-ok источник не может иметь страницы", "format")
        pages += len(names)
    if pages > MAX_FILES:
        raise ArchiveError("manifest: число страниц превышает лимит архива", "oversized")
    return collected, stale_after, pages


def validate_page(payload, source):
    """Страница — ровно данные publisher-а: `text` (строка) и необязательные `records` записей с
    `source`/`text`. Содержимое — недоверенные данные: ничего из него не используется как путь,
    команда или инструкция."""
    if not isinstance(payload, dict) or set(payload) not in ({"text"}, {"text", "records"}) \
            or not isinstance(payload["text"], str):
        raise ArchiveError("страница диагностики не соответствует формату", "format")
    if "records" not in payload:
        return
    records = payload["records"]
    if not isinstance(records, list):
        raise ArchiveError("страница: records не список", "format")
    for record in records:
        if not isinstance(record, dict) or record.get("source") != source \
                or not isinstance(record.get("text"), str):
            raise ArchiveError("страница: недопустимая запись", "format")
        if record.get("timestamp") is not None and _parse_stamp(record["timestamp"]) is None:
            raise ArchiveError("страница: недопустимая метка времени записи", "format")


def download_generation(transport, credentials, assignment):
    """Скачать одно поколение: latest один раз → immutable manifest → страницы.
    После выбора поколения refresh на ВМ не влияет; страницы разных поколений не смешиваются."""
    password = credentials.password()
    latest = transport.json(credentials.origin, MANIFEST_NAME, password, credentials.ca_file,
                            MANIFEST_LIMIT)
    collected, stale_after, page_count = validate_manifest(latest, assignment)
    generation = latest["generation"]
    immutable = transport.json(credentials.origin, generation + "-manifest.json", password,
                               credentials.ca_file, MANIFEST_LIMIT)
    validate_manifest(immutable, assignment, generation)
    if json.dumps(immutable, sort_keys=True) != json.dumps(latest, sort_keys=True):
        raise ArchiveError("immutable manifest поколения не совпадает с latest", "format")
    files = {}
    total = 0
    for source in SOURCES:
        for name in immutable["sources"][source]["pages"]:
            raw = transport.get(credentials.origin, name, password, credentials.ca_file, PAGE_LIMIT)
            total += len(raw)
            if total > MAX_TOTAL_BYTES or len(files) >= MAX_FILES:
                raise ArchiveError("архив превышает суммарный лимит", "oversized")
            validate_page(_load_json(raw), source)
            files[name] = raw
    if len(files) != page_count:
        raise ArchiveError("число страниц не совпадает с manifest", "format")
    return latest, files


def download_with_retry(transport, credentials, assignment, attempts=RETRY_ATTEMPTS):
    """Поколение может истечь во время скачивания (read window). Ограниченный повтор на новое
    поколение допустим ТОЛЬКО до фиксации ссылки: страницы разных поколений не смешиваются."""
    for attempt in range(attempts):
        try:
            return download_generation(transport, credentials, assignment)
        except ArchiveError as error:
            # 404 устаревшего поколения и рассинхронизация latest/immutable при refresh.
            if error.category in ("http", "format") and attempt + 1 < attempts:
                continue
            raise
    raise ArchiveError("поколение диагностики истекло во время скачивания", "http")


def evidence_status(manifest):
    """`complete` / `partial` / `source_failures` по фактическим статусам источников поколения.
    Заранее объявленная недоступность `controller-delivery` — известный пробел, а не сбой."""
    statuses = {name: source.get("status") for name, source in manifest["sources"].items()}
    failed = sorted(name for name, status in statuses.items()
                    if status not in ("ok", "unavailable") or (status == "unavailable"
                                                               and name != KNOWN_UNAVAILABLE))
    if failed:
        return "source_failures"
    partial = any(status != "ok" for status in statuses.values()) or any(
        bool(source.get("partial", False)) for source in manifest["sources"].values())
    return "partial" if partial else "complete"


def _libc():
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    return _LIBC


def _publish(staging, destination):
    """Атомарно поставить staging на место destination, не заменяя существующий каталог."""
    renameat2 = getattr(_libc(), "renameat2", None)
    if renameat2 is None:
        raise ArchiveError("публикация без перезаписи не поддерживается системой", "publish")
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    if renameat2(_AT_FDCWD, os.fsencode(staging), _AT_FDCWD, os.fsencode(destination),
                 _RENAME_NOREPLACE) == 0:
        return
    code = ctypes.get_errno()
    if code in (errno.EEXIST, errno.ENOTEMPTY):
        raise FileExistsError(code, os.strerror(code), destination)
    raise ArchiveError("не удалось опубликовать архив: %s" % os.strerror(code), "publish")


def _private_dir(path):
    """Существующий/созданный каталог ровно 0700 нашего uid, не symlink; иначе — отказ.
    Как у solution_snapshot: несовпадение прав означает чужую/испорченную структуру."""
    if os.path.lexists(path):
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ArchiveError("ожидался private каталог, найден другой объект", "publish")
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != PRIVATE_MODE:
            raise ArchiveError("каталог должен принадлежать нам с правами 0700", "publish")
        return
    os.mkdir(path, PRIVATE_MODE)


def _write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, FILE_MODE)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)
    if stat.S_IMODE(os.lstat(path).st_mode) != FILE_MODE:
        raise ArchiveError("не удалось выставить права 0600", "publish")


def _scan_archive(root):
    """Фактические файлы архива: относительный путь -> (size, sha256); только обычные 0600."""
    found = {}
    for directory, _, filenames in os.walk(root):
        for filename in filenames:
            full = os.path.join(directory, filename)
            info = os.lstat(full)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ArchiveError("в архиве не обычный файл", "integrity")
            if stat.S_IMODE(info.st_mode) != FILE_MODE:
                raise ArchiveError("файл архива с неверными правами", "integrity")
            digest = hashlib.sha256()
            size = 0
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 16), b""):
                    digest.update(chunk)
                    size += len(chunk)
            found[os.path.relpath(full, root).replace(os.sep, "/")] = (size, digest.hexdigest())
    return found


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True).encode("utf-8")


def build_manifest(assignment, submitted_sha, upstream, files, stale, status, redaction_note, now):
    """Manifest архива на контроллере: привязка задания/сдачи и целостность файлов. Attempted SHA
    у записей активации — свойство исходных записей, не атрибут архива (см. sha_attribution)."""
    entries = [{"name": name, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
               for name, raw in sorted(files.items())]
    return {
        "kind": "diagnostics-archive",
        "assignment_id": assignment,
        "submitted_sha": submitted_sha,
        "generation": upstream["generation"],
        "collected_at": upstream["collected_at"],
        "archived_at": now.astimezone(dt.timezone.utc).isoformat(),
        "stale": stale,
        "evidence_status": status,
        "evidence_partial": status != "complete" or stale,
        "stale_after_seconds": upstream["stale_after_seconds"],
        "source_statuses": {name: source.get("status") for name, source in upstream["sources"].items()},
        "source_partial": {name: bool(source.get("partial", False))
                           for name, source in upstream["sources"].items()},
        "source_reasons": {name: source.get("reason") for name, source in upstream["sources"].items()
                           if source.get("reason")},
        "bounds": {name: source["bounds"] for name, source in upstream["sources"].items()
                   if isinstance(source.get("bounds"), dict)},
        "limits": {"manifest_bytes": MANIFEST_LIMIT, "page_bytes": PAGE_LIMIT,
                   "max_pages_per_source": MAX_PAGES_PER_SOURCE, "max_files": MAX_FILES,
                   "max_total_bytes": MAX_TOTAL_BYTES},
        "retention": upstream.get("retention"),
        "gap": upstream.get("gap"),
        "redaction": upstream.get("redaction"),
        "redaction_note": redaction_note,
        "time_filtering": upstream.get("time_filtering"),
        "sha_attribution": upstream.get("sha_attribution"),
        "untrusted": True,
        "content_note": "redacted diagnostic snapshot only; not a database/table/runtime file dump",
        "upstream_manifest_sha256": hashlib.sha256(_canonical(upstream)).hexdigest(),
        "total_files": len(entries),
        "total_bytes": sum(entry["size"] for entry in entries),
        "files": entries,
    }


def _recorded_files(document):
    """Файлы archive manifest: имя по allowlist, size и sha256, без дубликатов; записи согласованы
    с итоговыми total_files/total_bytes и укладываются в существующие лимиты архива."""
    if not isinstance(document, dict) or not isinstance(document.get("files"), list):
        raise ArchiveError("archive manifest повреждён", "integrity")
    recorded = {}
    for entry in document["files"]:
        if (not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
                or entry["name"] in recorded or PAGE_NAME_RE.fullmatch(entry["name"]) is None
                or not isinstance(entry.get("size"), int) or isinstance(entry.get("size"), bool)
                or entry["size"] < 0
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
            raise ArchiveError("archive manifest повреждён", "integrity")
        recorded[entry["name"]] = (entry["size"], entry["sha256"])
    total = sum(size for size, _ in recorded.values())
    if len(recorded) > MAX_FILES or total > MAX_TOTAL_BYTES:
        raise ArchiveError("архив превышает суммарный лимит", "oversized")
    if document.get("total_files") != len(recorded) or document.get("total_bytes") != total:
        raise ArchiveError("archive manifest несогласован", "integrity")
    return recorded


def verify_existing(destination, archive_manifest):
    """Reuse: существующий архив принимается только при совпадении задания/SHA/поколения и
    РЕАЛЬНОМ совпадении байтов каждого файла с только что скачанными. Самосогласованную подмену
    (файл вместе с его записью) не пропускает: ожидание — свежие байты источника."""
    try:
        raw = _private_bytes(os.path.join(destination, ARCHIVE_MANIFEST_NAME),
                             MAX_ARCHIVE_MANIFEST_BYTES, "archive manifest")
    except ArchiveError:
        raise ArchiveError("существующий архив не содержит читаемого manifest", "integrity") from None
    document = _load_json(raw.decode("utf-8"))
    if not isinstance(document, dict):
        raise ArchiveError("существующий archive manifest повреждён", "integrity")
    for key in ("kind", "assignment_id", "submitted_sha", "generation"):
        if document.get(key) != archive_manifest[key]:
            raise ArchiveError("существующий архив относится к другому заданию/SHA/поколению", "integrity")
    expected = {entry["name"]: (entry["size"], entry["sha256"]) for entry in archive_manifest["files"]}
    if _recorded_files(document) != expected:
        raise ArchiveError("существующий архив не совпадает со свежими данными источника", "integrity")
    actual = _scan_archive(destination)
    actual.pop(ARCHIVE_MANIFEST_NAME, None)
    if actual != expected:
        raise ArchiveError("существующий архив повреждён или подменён", "integrity")
    return document


def verify_local_reference(destination, reference):
    """Повтор сдачи по зафиксированной в lifecycle ссылке — без обращения к ВМ и без смены поколения.

    Каталог — наш private 0700; archive manifest — обычный файл 0600 нашего uid, канонически
    совпадающий с frozen `manifest_sha256` и относящийся к тому же заданию/SHA/поколению. Состав
    архива — строго плоский набор имён из manifest; каждый файл проверяется на обычный 0600 нашего
    uid, size ДО чтения и sha256, всё в существующих лимитах. Расхождение — отказ: повреждённый
    архив не перезаписывается и не заменяется новым поколением.
    """
    if not isinstance(reference, dict):
        raise ArchiveError("зафиксированная ссылка на архив повреждена", "integrity")
    for key, pattern in (("assignment_id", None), ("submitted_sha", r"[0-9a-f]{40}"),
                         ("generation", r"[0-9a-f]{32}"), ("manifest_sha256", r"[0-9a-f]{64}")):
        value = reference.get(key)
        if (not isinstance(value, str) or not value
                or (pattern is not None and re.fullmatch(pattern, value) is None)):
            raise ArchiveError("зафиксированная ссылка на архив повреждена", "integrity")
    try:
        info = os.lstat(destination)
    except OSError:
        raise ArchiveError("архив по зафиксированной ссылке не найден", "integrity") from None
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != PRIVATE_MODE):
        raise ArchiveError("архив по зафиксированной ссылке не является нашим private каталогом 0700",
                           "integrity")
    try:
        raw = _private_bytes(os.path.join(destination, ARCHIVE_MANIFEST_NAME),
                             MAX_ARCHIVE_MANIFEST_BYTES, "archive manifest")
        document = _load_json(raw.decode("utf-8"))
    except (ArchiveError, UnicodeDecodeError):
        raise ArchiveError("архив по зафиксированной ссылке не содержит читаемого manifest",
                           "integrity") from None
    if not isinstance(document, dict) or document.get("kind") != "diagnostics-archive":
        raise ArchiveError("архив по зафиксированной ссылке повреждён", "integrity")
    for key in ("assignment_id", "submitted_sha", "generation"):
        if document.get(key) != reference[key]:
            raise ArchiveError("архив не относится к зафиксированной ссылке", "integrity")
    if hashlib.sha256(_canonical(document)).hexdigest() != reference["manifest_sha256"]:
        raise ArchiveError("архив не совпадает с зафиксированным manifest digest", "integrity")
    expected = _recorded_files(document)
    try:
        names = os.listdir(destination)
    except OSError:
        raise ArchiveError("архив по зафиксированной ссылке не читается", "integrity") from None
    if set(names) != set(expected) | {ARCHIVE_MANIFEST_NAME}:
        raise ArchiveError("состав файлов архива не совпадает с manifest", "integrity")
    for name, (size, digest) in sorted(expected.items()):
        try:
            fd = os.open(os.path.join(destination, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise ArchiveError("файл архива не читается", "integrity") from None
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if (not stat.S_ISREG(opened.st_mode) or stat.S_IMODE(opened.st_mode) != FILE_MODE
                    or opened.st_uid != os.geteuid() or opened.st_size != size):
                # размер сверяется ДО чтения: неожиданно большой файл не читается целиком
                raise ArchiveError("файл архива не совпадает с manifest", "integrity")
            data = handle.read(size + 1)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ArchiveError("файл архива повреждён или подменён", "integrity")
    return document


def archive_generation(transport, credentials, assignment, submitted_sha, output_parent,
                       known_secrets=(), now=None):
    """Скачать и сохранить immutable архив одного поколения ДО stop/revoke.

    Partial/stale поколение сохраняется с явным `evidence_partial` — это не «все логи собраны».
    Существующий архив того же поколения переиспользуется только с реальной сверкой байтов.
    Повтор по уже зафиксированной lifecycle-ссылке сюда не попадает: он идёт без сети через
    `verify_local_reference`.
    """
    if not ASSIGNMENT_RE.fullmatch(assignment or "") or not SHA_RE.fullmatch(submitted_sha or ""):
        raise ArchiveError("неверный assignment id или submitted SHA", "config")
    now = now or _now()
    # Пароль входа известен доверенному archiver-у всегда: он идёт в повторную очистку вместе
    # со значениями вызывающего (реквизиты кандидата), независимо от набора known_secrets.
    try:
        entry_password = credentials.password()
    except ArchiveError as exc:
        raise ArchiveError("конфигурация источника диагностики недействительна: %s" % exc,
                           "config") from None
    upstream, files = download_with_retry(transport, credentials, assignment)
    secrets = sorted({entry_password, *(value for value in known_secrets
                                         if isinstance(value, str) and value)},
                     key=len, reverse=True)
    # Повторное исключение известных значений ДО записи: источник уже чистил свои секреты,
    # но контроллер знает пароль входа и реквизиты кандидата, которых collector мог не знать.
    cleaned = {}
    for name, raw in files.items():
        cleaned[name] = _canonical(redact_data(_load_json(raw), secrets))
    cleaned_manifest = redact_data(upstream, secrets)
    validate_manifest(cleaned_manifest, assignment)
    # Повторная очистка меняет только значения-строки. Имена поколений/страниц определяют пути
    # файлов: если известное значение совпало с ними, архив был бы внутренне противоречив — отказ.
    _require_identity_preserved(upstream, cleaned_manifest)
    collected = _parse_stamp(cleaned_manifest["collected_at"])
    stale = (now - collected).total_seconds() > cleaned_manifest["stale_after_seconds"]
    status = evidence_status(cleaned_manifest)
    redaction_note = ("known controller values (entry password, candidate credentials) re-redacted "
                      "in values and object keys; upstream redaction policy: %s"
                      % (cleaned_manifest.get("redaction") or "n/a"))
    archive_manifest = build_manifest(assignment, submitted_sha, cleaned_manifest, cleaned, stale,
                                      status, redaction_note, now)
    assignment_dir = os.path.join(output_parent, assignment)
    _private_dir(output_parent)
    _private_dir(assignment_dir)
    destination = os.path.join(assignment_dir, upstream["generation"])

    def result(document, reused):
        return {"status": "archived", "assignment_id": assignment, "submitted_sha": submitted_sha,
                "generation": upstream["generation"], "destination": destination,
                "collected_at": archive_manifest["collected_at"], "stale": stale,
                "evidence_status": status, "evidence_partial": archive_manifest["evidence_partial"],
                "source_statuses": archive_manifest["source_statuses"],
                "total_files": archive_manifest["total_files"],
                "total_bytes": archive_manifest["total_bytes"],
                "manifest_sha256": hashlib.sha256(_canonical(document)).hexdigest(),
                "reused": reused}

    if os.path.lexists(destination):
        return result(verify_existing(destination, archive_manifest), True)
    staging = tempfile.mkdtemp(dir=assignment_dir, prefix=STAGING_PREFIX)
    try:
        os.chmod(staging, PRIVATE_MODE)
        for name, raw in cleaned.items():
            _write_private(os.path.join(staging, name), raw)
        manifest_raw = (json.dumps(archive_manifest, ensure_ascii=True, indent=2, sort_keys=True)
                        + "\n").encode("utf-8")
        if len(manifest_raw) > MAX_ARCHIVE_MANIFEST_BYTES:
            raise ArchiveError("archive manifest больше предела", "oversized")
        _write_private(os.path.join(staging, ARCHIVE_MANIFEST_NAME), manifest_raw)
        scanned = _scan_archive(staging)
        expected = {entry["name"]: (entry["size"], entry["sha256"]) for entry in archive_manifest["files"]}
        scanned.pop(ARCHIVE_MANIFEST_NAME, None)
        if scanned != expected:
            raise ArchiveError("staging не совпал со скачанными данными: публикация отменена", "integrity")
        try:
            _publish(staging, destination)
        except FileExistsError:
            # Параллельная попытка заняла destination: не перетираем и не удаляем, принимаем
            # только архив, совпавший со свежими байтами источника.
            return result(verify_existing(destination, archive_manifest), True)
        staging = None
    finally:
        if staging is not None and os.path.lexists(staging):
            shutil.rmtree(staging, ignore_errors=True)
    return result(archive_manifest, False)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="archive_diagnostics.py",
        description="Immutable архив очищенного диагностического поколения вне ВМ (#45 C1b).")
    parser.add_argument("--credentials", required=True,
                        help="private JSON 0600: origin, ca_file, password_file")
    parser.add_argument("--assignment", required=True)
    parser.add_argument("--submitted-sha", required=True)
    parser.add_argument("--output-parent", required=True,
                        help="private каталог 0700 вне Git/HTTP для архивов диагностики")
    args = parser.parse_args(argv)
    try:
        credentials = load_credentials(args.credentials)
        result = archive_generation(Transport(), credentials, args.assignment, args.submitted_sha,
                                    args.output_parent)
    except ArchiveError as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
