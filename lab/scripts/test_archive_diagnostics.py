"""Immutable архив очищенной диагностики (#45 C1b) — только synthetic данные.

Сеть запрещена (socket guard). Поколение диагностики публикуется НАСТОЯЩИМ collector-ом
(`collect_diagnostics.publish`) на tempFS, fake transport отдаёт его файлы по именам — так
проверяется реальная схема publisher-а, а не самостоятельно выдуманный manifest. Проверяются:
порядок latest -> immutable manifest -> страницы, привязка assignment/поколения, refresh во время
скачивания, истёкшее поколение, отказы auth/redirect/oversized/malformed/чужое задание, повторное
исключение известных секретов, атомарная публикация без перезаписи, reuse с реальной сверкой
байтов и подмена. Ни Docker, ни HTTP-сервера, ни кандидатского кода.
"""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import unittest
from unittest import mock

import archive_diagnostics as archiver
import collect_diagnostics as collector

ASSIGNMENT = "own"
SHA = "a" * 40
OTHER_SHA = "b" * 40


class _Response:
    """Минимальный ответ opener-а: статус, content type, тело; read() уважает переданный лимит."""

    def __init__(self, status, ctype, body):
        self.status = status
        self.ctype = ctype
        self.body = body

    @property
    def headers(self):
        return self

    def get_content_type(self):
        return self.ctype

    def read(self, limit):
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeTransport:
    """Отдаёт файлы настоящего publisher-а по запрошенному имени. `on_get` — сценарные помехи
    (refresh, 404, подмена), возвращают байты вместо файла либо None."""

    def __init__(self, directory, on_get=None):
        self.directory = directory
        self.on_get = on_get
        self.calls = []

    def get(self, origin, name, password, ca_file, limit):
        self.calls.append(name)
        if self.on_get is not None:
            override = self.on_get(self, name)
            if override is not None:
                return override
        path = self.directory / name
        if not path.exists():
            raise archiver.ArchiveError("not found", "http")
        data = path.read_bytes()
        if len(data) > limit:
            raise archiver.ArchiveError("response oversized", "oversized")
        return data

    def json(self, origin, name, password, ca_file, limit):
        return archiver._load_json(self.get(origin, name, password, ca_file, limit))


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True).encode("utf-8")


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.page = self.root / "page"
        self.page.mkdir(mode=0o700)
        self.parent = self.root / "archives"
        self.parent.mkdir(mode=0o700)
        self.credentials = archiver.Credentials("https://lab-ctl.example.test:8443", None,
                                               str(self.root / "unused-page-password"))
        guard = mock.patch.object(socket, "create_connection",
                                  side_effect=AssertionError("no network"))
        guard.start()
        self.addCleanup(guard.stop)

    # --- helpers
    def publish(self, sources=None, secrets=("synthetic-secret",), now=None):
        """Поколение НАСТОЯЩЕГО publisher-а. По умолчанию все источники ok, кроме заранее
        объявленного `controller-delivery` (unavailable) — реальный лучший случай collector-а.
        Явный `sources` заменяет конкретные источники, остальные остаются ok."""
        self.secrets = list(secrets)
        base = {name: "line\n" for name in collector.SERVICES}
        base.update({
            "airflow-task": [{"timestamp": "2026-12-10T09:00:00Z", "file": "dag/a/task.log",
                              "query_id": None, "source": "airflow-task", "record": 0,
                              "continuation": False, "text": "task line\n"}],
            "clickhouse-query": [{"timestamp": "2026-12-10T09:00:00Z", "file": None,
                                  "query_id": "q-1", "source": "clickhouse-query", "record": 0,
                                  "continuation": False, "text": "DB::Exception: synth\n"}],
            "bi-build": [],
            "deploy": [],
        })
        if sources:
            base.update(sources)
        return collector.publish(self.page, ASSIGNMENT, base, self.secrets, now=now)

    def assert_nothing_archived(self):
        # Архиватор отказывает ДО создания каталога задания: отсутствующий каталог — тоже «ничего».
        target = self.parent / ASSIGNMENT
        self.assertTrue(not target.exists() or os.listdir(target) == [],
                        "отказ не должен оставлять архив: %r"
                        % (os.listdir(target) if target.exists() else None))

    def run_archive(self, transport, secrets=(), now=None, sha=SHA, assignment=ASSIGNMENT,
                    password="synthetic-page"):
        # пароль входа — из настоящего private файла 0600 (как в production), не из аргумента
        path = self.root / ("page-password-%d" % len(list(self.root.iterdir())))
        path.write_text(password + "\n")
        path.chmod(0o600)
        credentials = archiver.Credentials(self.credentials.origin, self.credentials.ca_file,
                                            str(path))
        return archiver.archive_generation(transport, credentials, assignment, sha,
                                           str(self.parent), known_secrets=secrets, now=now)

    def read_manifest(self, destination):
        return json.loads((Path(destination) / archiver.ARCHIVE_MANIFEST_NAME).read_text())

    # --- основной сценарий
    def test_archive_generation_from_real_publisher_schema(self):
        manifest = self.publish({"bi": "Traceback (most recent call last):\n  File x.py, line 1\n"})
        generation = manifest["generation"]
        transport = FakeTransport(self.page / "diagnostics")
        result = self.run_archive(transport)
        destination = Path(result["destination"])
        self.assertEqual(destination, self.parent / ASSIGNMENT / generation)
        self.assertEqual(result["status"], "archived")
        # реальный collector всегда имеет известный пробел controller-delivery -> partial, не complete
        self.assertEqual(result["evidence_status"], "partial")
        self.assertTrue(result["evidence_partial"])
        self.assertFalse(result["stale"])
        self.assertFalse(result["reused"])
        # порядок: latest manifest один раз -> immutable manifest того же поколения -> страницы
        self.assertEqual(transport.calls[0], "manifest.json")
        self.assertEqual(transport.calls[1], generation + "-manifest.json")
        self.assertTrue(all(name.startswith(generation + "-") for name in transport.calls[2:]))
        document = self.read_manifest(destination)
        self.assertEqual(document["kind"], "diagnostics-archive")
        self.assertEqual(document["assignment_id"], ASSIGNMENT)
        self.assertEqual(document["submitted_sha"], SHA)
        self.assertEqual(document["generation"], generation)
        self.assertEqual(document["evidence_status"], "partial")
        self.assertTrue(document["untrusted"])
        self.assertEqual(document["total_files"],
                         sum(len(source["pages"]) for source in manifest["sources"].values()))
        self.assertEqual(document["total_bytes"], sum(f["size"] for f in document["files"]))
        # digest в manifest = реально сохранённые байты; содержимое семантически равно странице
        # publisher-а (повторная сериализация/очистка известных значений меняет байты, не смысл)
        for entry in document["files"]:
            stored = (destination / entry["name"]).read_bytes()
            self.assertEqual(entry["sha256"], hashlib.sha256(stored).hexdigest())
            self.assertEqual(entry["size"], len(stored))
            self.assertEqual(json.loads(stored),
                             json.loads((self.page / "diagnostics" / entry["name"]).read_bytes()))
            self.assertEqual(stat.S_IMODE(os.stat(destination / entry["name"]).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(destination).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(destination / archiver.ARCHIVE_MANIFEST_NAME).st_mode), 0o600)
        self.assertEqual(result["manifest_sha256"],
                         hashlib.sha256(canonical(document)).hexdigest())
        self.assertNotIn("synthetic-secret", json.dumps(document))
        # ни staging, ни временных файлов не осталось
        self.assertEqual(sorted(os.listdir(self.parent / ASSIGNMENT)), [generation])

    def test_failed_and_stale_generation_is_archived_as_evidence_partial(self):
        self.publish({"airflow-task": {"failure": "failed"}})
        result = self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertEqual(result["evidence_status"], "source_failures")
        self.assertTrue(result["evidence_partial"])
        document = self.read_manifest(result["destination"])
        self.assertEqual(document["source_statuses"]["airflow-task"], "failed")
        self.assertEqual(result["source_statuses"]["airflow-task"], "failed")
        self.assertIn("airflow-task", document["source_reasons"])
        self.assertIn("controller-delivery", document["source_statuses"])
        # stale: collected_at старше stale_after_seconds; источники ok, но evidence_partial из-за stale
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=10 * 60)).isoformat()
        self.publish(now=old)
        result = self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertTrue(result["stale"])
        self.assertTrue(result["evidence_partial"])
        self.assertEqual(result["evidence_status"], "partial")
        self.assertTrue(self.read_manifest(result["destination"])["stale"])

    def test_known_unavailable_controller_delivery_is_partial_not_failure(self):
        self.publish()
        result = self.run_archive(FakeTransport(self.page / "diagnostics"))
        # controller-delivery объявлен unavailable заранее; остальные ok -> известный пробел, не сбой
        self.assertEqual(result["evidence_status"], "partial")
        self.assertTrue(result["evidence_partial"])
        document = self.read_manifest(result["destination"])
        self.assertEqual(document["source_statuses"]["controller-delivery"], "unavailable")
        self.assertNotIn("airflow-task", document["source_reasons"])

    def test_refresh_during_download_keeps_selected_generation(self):
        first = self.publish({"bi": "first generation\n"})
        generation = first["generation"]
        second = self.publish({"bi": "second generation\n"})
        self.assertNotEqual(second["generation"], generation)
        # На ВМ уже второе поколение (первое retained в read window). Архивируется ровно latest
        # (G2): его immutable manifest и ЕГО страницы; страницы G1 не смешиваются.
        transport = FakeTransport(self.page / "diagnostics")
        result = self.run_archive(transport)
        self.assertEqual(result["generation"], second["generation"])
        document = self.read_manifest(result["destination"])
        self.assertTrue(document["files"])
        self.assertTrue(all(name.startswith(second["generation"] + "-") for name in
                            (f["name"] for f in document["files"])))
        self.assertNotIn(generation, json.dumps(document["files"]))

    def test_race_latest_then_refresh_before_immutable_retries_new_generation(self):
        # Честная гонка: latest прочитан (G1), ВМ обновилась и <G1>-manifest.json уже недоступен.
        # Ограниченный повтор читает latest заново -> G2; страницы разных поколений не смешиваются.
        first = self.publish({"bi": "first generation\n"})
        generation = first["generation"]
        directory = self.page / "diagnostics"
        state = {"switched": False}

        def on_get(transport, name):
            if name == generation + "-manifest.json" and not state["switched"]:
                self.publish({"bi": "second generation\n"})   # refresh на ВМ
                state["switched"] = True
                raise archiver.ArchiveError("not found", "http")
            return None
        transport = FakeTransport(directory, on_get=on_get)
        result = self.run_archive(transport)
        self.assertNotEqual(result["generation"], generation)
        document = self.read_manifest(result["destination"])
        self.assertTrue(all(name.startswith(result["generation"] + "-") for name in
                            (f["name"] for f in document["files"])))
        # в архиве только одно поколение: страницы G1 не смешаны и не оставлены
        self.assertEqual(os.listdir(self.parent / ASSIGNMENT), [result["generation"]])
        self.assertLessEqual(transport.calls.count("manifest.json"), archiver.RETRY_ATTEMPTS)

    def test_expired_generation_retry_is_bounded_and_does_not_mix_pages(self):
        self.publish({"bi": "only generation\n"})
        calls = []

        def on_get(transport, name):
            calls.append(name)
            # любая страница -> 404, как будто поколение истекло в момент скачивания
            if name not in ("manifest.json",) and not name.endswith("-manifest.json"):
                raise archiver.ArchiveError("not found", "http")
            return None
        transport = FakeTransport(self.page / "diagnostics", on_get=on_get)
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(transport)
        self.assertEqual(raised.exception.category, "http")
        # ограниченно: не бесконечный цикл
        self.assertEqual(calls.count("manifest.json"), archiver.RETRY_ATTEMPTS)
        self.assert_nothing_archived()

    def test_archive_failure_leaves_no_partial_directory(self):
        self.publish()
        state = {"n": 0}

        def on_get(transport, name):
            # все страницы недоступны (поколение истекло): ограниченный повтор -> отказ
            if "-bi-" in name or "-airflow-" in name or "-clickhouse-" in name:
                state["n"] += 1
                raise archiver.ArchiveError("not found", "http")
            return None
        transport = FakeTransport(self.page / "diagnostics", on_get=on_get)
        with self.assertRaises(archiver.ArchiveError):
            self.run_archive(transport)
        self.assert_nothing_archived()

    # --- reuse и целостность
    def test_repeat_archive_reuses_same_generation_with_real_verification(self):
        manifest = self.publish({"bi": "Traceback\n"})
        generation = manifest["generation"]
        first = self.run_archive(FakeTransport(self.page / "diagnostics"))
        again = self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertEqual(first["generation"], generation)
        self.assertEqual(again["destination"], first["destination"])
        self.assertTrue(again["reused"])
        self.assertEqual(again["manifest_sha256"], first["manifest_sha256"])
        self.assertEqual(sorted(os.listdir(self.parent / ASSIGNMENT)), [generation])

    def test_reuse_refuses_tampered_page_and_foreign_or_mismatched_archive(self):
        manifest = self.publish({"bi": "Traceback\n"})
        first = self.run_archive(FakeTransport(self.page / "diagnostics"))
        destination = Path(first["destination"])
        page = next(p for p in destination.iterdir() if p.name != archiver.ARCHIVE_MANIFEST_NAME)
        original = page.read_bytes()
        # 1. подмена страницы
        page.write_bytes(b'{"text": "tampered"}')
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertEqual(raised.exception.category, "integrity")
        self.assertEqual(page.read_bytes(), b'{"text": "tampered"}', "повреждённый архив не перезаписывается")
        page.write_bytes(original)
        # 2. подмена archive manifest (другой submitted_sha)
        document = self.read_manifest(destination)
        document["submitted_sha"] = OTHER_SHA
        (destination / archiver.ARCHIVE_MANIFEST_NAME).write_bytes(canonical(document))
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertEqual(raised.exception.category, "integrity")
        # 3. самосогласованная подмена: страница И её запись в manifest
        document = self.read_manifest(destination)
        document["submitted_sha"] = SHA
        tampered = b'{"text": "consistent tamper"}'
        for entry in document["files"]:
            entry["size"] = len(tampered)
            entry["sha256"] = hashlib.sha256(tampered).hexdigest()
        document["total_bytes"] = sum(e["size"] for e in document["files"])
        (destination / archiver.ARCHIVE_MANIFEST_NAME).write_bytes(canonical(document))
        for entry in document["files"]:
            (destination / entry["name"]).write_bytes(tampered)
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertEqual(raised.exception.category, "integrity")

    def test_archive_refuses_foreign_assignment(self):
        self.publish()
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(FakeTransport(self.page / "diagnostics"), assignment="other")
        self.assertEqual(raised.exception.category, "format")
        # чужое задание отвергается ДО создания какого-либо каталога
        self.assertEqual(os.listdir(self.parent), [])

    # --- недоверенный источник
    def test_refuses_malformed_manifest_and_pages(self):
        self.publish()
        directory = self.page / "diagnostics"
        manifest_name = next(p for p in os.listdir(directory) if p.endswith("-manifest.json"))
        good_manifest = (directory / manifest_name).read_bytes()
        good_latest = (directory / "manifest.json").read_bytes()
        cases = {
            "path traversal page": lambda d: json.loads(good_manifest) | {
                "sources": dict(json.loads(good_manifest)["sources"],
                                **{"bi": dict(json.loads(good_manifest)["sources"]["bi"],
                                              pages=["../../etc/passwd"])})},
            "extra source key": lambda d: dict(d, sources=dict(d["sources"], extra={"status": "ok", "pages": []})),
            "bad status": lambda d: dict(d, sources=dict(d["sources"], bi={"status": "weird", "pages": []})),
            "pages on failed source": lambda d: dict(d, sources=dict(d["sources"],
                                                                      bi={"status": "failed",
                                                                          "pages": [d["generation"] + "-bi-0.json"]})),
            "page name mismatch": lambda d: dict(d, sources=dict(d["sources"],
                                                                  bi={"status": "ok", "pages": [d["generation"] + "-other-0.json"]})),
            "missing untrusted flag": lambda d: {k: v for k, v in d.items() if k != "untrusted"},
            "naive collected_at": lambda d: dict(d, collected_at="2026-12-10T09:00:00"),
        }
        for label, mutate in cases.items():
            with self.subTest(label=label):
                document = mutate(json.loads(good_manifest))
                (directory / manifest_name).write_bytes(canonical(document))
                (directory / "manifest.json").write_bytes(canonical(document))
                with self.assertRaises(archiver.ArchiveError):
                    self.run_archive(FakeTransport(directory))
                self.assert_nothing_archived()
        (directory / manifest_name).write_bytes(good_manifest)
        (directory / "manifest.json").write_bytes(good_latest)
        page = next(p for p in os.listdir(directory) if "-bi-" in p)
        (directory / page).write_bytes(b'{"text": 1}')
        with self.assertRaises(archiver.ArchiveError):
            self.run_archive(FakeTransport(directory))
        self.assert_nothing_archived()

    def test_refuses_oversized_and_auth_and_redirect_categories(self):
        self.publish()
        directory = self.page / "diagnostics"
        page = next(p for p in os.listdir(directory) if "-bi-" in p)
        with mock.patch.object(archiver, "PAGE_LIMIT", 8):
            with self.assertRaises(archiver.ArchiveError) as raised:
                self.run_archive(FakeTransport(directory))
            self.assertEqual(raised.exception.category, "oversized")
        # суммарный лимит: одна страница больше MAX_TOTAL_BYTES -> oversized
        with mock.patch.object(archiver, "MAX_TOTAL_BYTES", 8):
            with self.assertRaises(archiver.ArchiveError) as raised:
                self.run_archive(FakeTransport(directory))
            self.assertEqual(raised.exception.category, "oversized")
        (directory / page).unlink()
        # auth / redirect: Transport.get маппит сетевые ошибки в фиксированные категории
        import urllib.error
        import urllib.request
        transport = archiver.Transport()
        with mock.patch.object(urllib.request, "build_opener") as build:
            build.return_value.open.side_effect = urllib.error.HTTPError(
                "https://x", 401, "Unauthorized", {}, None)
            with self.assertRaises(archiver.ArchiveError) as raised:
                transport.get("https://lab-ctl.example.test", "manifest.json", "pw", None, 1024)
            self.assertEqual(raised.exception.category, "auth")
            build.return_value.open.side_effect = urllib.error.HTTPError(
                "https://x", 404, "NotFound", {}, None)
            with self.assertRaises(archiver.ArchiveError) as raised:
                transport.get("https://lab-ctl.example.test", "manifest.json", "pw", None, 1024)
            self.assertEqual(raised.exception.category, "http")
            build.return_value.open.side_effect = OSError("tls")
            with self.assertRaises(archiver.ArchiveError) as raised:
                transport.get("https://lab-ctl.example.test", "manifest.json", "pw", None, 1024)
            self.assertEqual(raised.exception.category, "network-tls")
        self.assertEqual(str(archiver.ArchiveError("x", "auth")), "x")

    def test_production_transport_uses_no_proxy_no_redirect_and_explicit_ca(self):
        import urllib.request
        captured = {}

        holder = {"response": _Response(200, "application/json", b'{"k": 1}')}

        def build_opener(*handlers):
            captured["handlers"] = handlers
            opener = mock.Mock()
            opener.open.side_effect = lambda request, timeout: holder["response"]
            captured["opener"] = opener
            return opener
        with mock.patch.object(urllib.request, "build_opener", side_effect=build_opener), \
                mock.patch.object(archiver.ssl, "create_default_context") as context:
            context.return_value = "ctx"
            transport = archiver.Transport()
            transport._opener_factory = None      # production-путь: настоящий build_opener
            raw = transport.get("https://lab-ctl.example.test:8443", "manifest.json", "pw", "/x/ca.pem", 1024)
            self.assertEqual(raw, b'{"k": 1}')
            context.assert_called_once_with(cafile="/x/ca.pem")
            handlers = captured["handlers"]
            self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) for h in handlers))
            self.assertTrue(any(isinstance(h, archiver._NoRedirect) for h in handlers))
            https = next(h for h in handlers if isinstance(h, urllib.request.HTTPSHandler))
            self.assertIs(https._context, "ctx")
            request = captured["opener"].open.call_args[0][0]
            self.assertEqual(request.full_url,
                             "https://lab-ctl.example.test:8443/diagnostics/manifest.json")
            # пароль не попадает в URL
            self.assertNotIn("pw", request.full_url)
            self.assertTrue(request.get_header("Authorization", "").startswith("Basic "))
            # не-JSON content type, не-200 статус и превышение лимита -> отказ (сеть по-прежнему закрыта)
            for status, ctype in ((500, "application/json"), (200, "text/html")):
                holder["response"] = _Response(status, ctype, b"{}")
                with self.assertRaises(archiver.ArchiveError) as raised:
                    transport.get("https://lab-ctl.example.test", "manifest.json", "pw", None, 10)
                self.assertEqual(raised.exception.category, "response")
            holder["response"] = _Response(200, "application/json", b"0123456789")
            with self.assertRaises(archiver.ArchiveError) as raised:
                transport.get("https://lab-ctl.example.test", "manifest.json", "pw", None, 4)
            self.assertEqual(raised.exception.category, "oversized")

    # --- повторное исключение известных секретов
    def test_known_controller_secrets_are_re_redacted_before_writing(self):
        self.publish({"bi": "line with controller-known-value inside\n"}, secrets=())
        result = self.run_archive(FakeTransport(self.page / "diagnostics"),
                                  secrets=("controller-known-value", "candidate-user"))
        document = self.read_manifest(result["destination"])
        self.assertNotIn("controller-known-value", json.dumps(document))
        bi = next(f for f in document["files"] if "-bi-" in f["name"])
        page = (Path(result["destination"]) / bi["name"]).read_text()
        self.assertIn("[REDACTED]", page)
        self.assertNotIn("controller-known-value", page)
        # секрет отсутствует во ВСЕХ файлах архива, включая manifest
        for path in Path(result["destination"]).iterdir():
            self.assertNotIn(b"controller-known-value", path.read_bytes(), path.name)
        # digest в manifest соответствует реально сохранённым (очищенным) байтам
        self.assertEqual(bi["sha256"], hashlib.sha256((Path(result["destination"]) / bi["name"]).read_bytes()).hexdigest())
        # запись о повторной очистке — в manifest
        self.assertIn("re-redacted", document["redaction_note"])

    # --- сокращённый круг C1b: пароль входа всегда участвует в повторной очистке
    def test_entry_password_from_real_credentials_is_redacted_in_values_and_keys(self):
        # Недоверенный источник отразил пароль входа (которым мы только что авторизовались) в тексте,
        # в metadata записи и в КЛЮЧАХ объектов страницы/manifest. Настоящий Credentials читает
        # пароль из private файла 0600; known_secrets вызывающего здесь пуст, как в standalone CLI.
        password = "Entry-Pass-7f3a"
        self.publish({
            "bi": "login ok for %s\n" % password,
            "airflow-task": [{"timestamp": "2026-12-10T09:00:00Z", "file": "dag/a/task.log",
                              "query_id": None, "source": "airflow-task", "record": 0,
                              "continuation": False, "text": "task line\n",
                              password: "reflected key", "meta": password}],
        }, secrets=())
        transport = FakeTransport(self.page / "diagnostics")
        result = self.run_archive(transport, password=password, secrets=())
        self.assertFalse(result["reused"])
        # пароль был запрошен именно из Credentials, а не передан через known_secrets
        destination = Path(result["destination"])
        self.assertTrue(result["total_files"] > 0)
        # пароль отсутствует в bytes ВСЕХ файлов архива и в archive manifest
        files = sorted(destination.iterdir())
        self.assertIn(destination / archiver.ARCHIVE_MANIFEST_NAME, files)
        for path in files:
            self.assertNotIn(password.encode(), path.read_bytes(), path.name)
            # JSON-экранирование не помогает спрятать значение: проверяем и в разобранном виде
            self.assertNotIn(password, json.dumps(json.loads(path.read_bytes()), ensure_ascii=False))
        # отраженный ключ объекта заменён, а не потерян вместе с данными
        task_page = next(path for path in files if "-airflow-task-" in path.name)
        records = json.loads(task_page.read_bytes())["records"]
        self.assertTrue(any(record.get("[REDACTED]") == "reflected key" for record in records))
        self.assertTrue(all(record.get("meta") == "[REDACTED]" for record in records))
        bi_page = next(path for path in files if "-bi-" in path.name)
        self.assertEqual(json.loads(bi_page.read_bytes())["text"], "login ok for [REDACTED]\n")
        # сам факт повторной очистки пароля входа обозначен в manifest
        document = self.read_manifest(destination)
        self.assertIn("entry password", document["redaction_note"])
        # digest в manifest соответствует реально очищенным байтам
        for entry in document["files"]:
            stored = (destination / entry["name"]).read_bytes()
            self.assertEqual(entry["sha256"], hashlib.sha256(stored).hexdigest())

    def test_entry_password_in_upstream_manifest_is_redacted_without_changing_identity(self):
        # Пароль входа может быть отражён и в manifest поколения (например, в reason источника):
        # он убирается, а generation/имена страниц — идентификаторы, по которым строится архив — нет.
        password = "Manifest-Pass-91c"
        self.publish({"airflow-task": {"failure": "failed"}}, secrets=())
        # подменяем reason уже опубликованного поколения: это данные, которые источник мог прислать
        directory = self.page / "diagnostics"
        generation_manifest = next(p for p in os.listdir(directory) if p.endswith("-manifest.json"))
        for name in (generation_manifest, "manifest.json"):
            document = json.loads((directory / name).read_bytes())
            document["sources"]["airflow-task"]["reason"] = "auth as %s rejected" % password
            (directory / name).write_bytes(canonical(document))
        result = self.run_archive(FakeTransport(directory), password=password)
        document = self.read_manifest(result["destination"])
        self.assertEqual(document["source_reasons"]["airflow-task"], "auth as [REDACTED] rejected")
        self.assertEqual(document["generation"], generation_manifest[:-len("-manifest.json")])
        for path in Path(result["destination"]).iterdir():
            self.assertNotIn(password.encode(), path.read_bytes(), path.name)

    def test_redaction_key_collision_is_refused_instead_of_losing_data(self):
        # Два разных ключа, сводящиеся к одному после очистки, молча слились бы с потерей данных.
        self.publish({"airflow-task": {"failure": "failed"}}, secrets=())
        directory = self.page / "diagnostics"
        generation_manifest = next(p for p in os.listdir(directory) if p.endswith("-manifest.json"))
        for name in (generation_manifest, "manifest.json"):
            document = json.loads((directory / name).read_bytes())
            document["sources"]["airflow-task"]["reason"] = "x"
            # "x-sec-sec" -> "x-[REDACTED]-sec", а "x-[REDACTED]-sec" уже есть: очистка ключей
            # столкнула бы два разных поля
            document["sources"]["airflow-task"]["extra"] = {"x-sec-sec": 1, "x-[REDACTED]-sec": 2}
            (directory / name).write_bytes(canonical(document))
        transport = FakeTransport(directory)
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(transport, secrets=("sec",))
        self.assertEqual(raised.exception.category, "format")
        self.assert_nothing_archived()

    def test_redact_data_handles_nested_values_and_keys(self):
        cleaned = archiver.redact_data({"k-sec": "v-sec", "plain": ["v-sec", 7, None, True]},
                                      ["sec"])
        self.assertEqual(cleaned, {"k-[REDACTED]": "v-[REDACTED]",
                                   "plain": ["v-[REDACTED]", 7, None, True]})

    def test_secret_equal_to_generation_or_page_name_refuses_instead_of_corrupting_paths(self):
        # Известное значение, совпавшее с идентификатором поколения/страницы, сделало бы архив
        # внутренне противоречив (имена файлов строятся из них): явный отказ, а не «очищенный» путь.
        manifest = self.publish()
        generation = manifest["generation"]
        transport = FakeTransport(self.page / "diagnostics")
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(transport, secrets=(generation,))
        self.assertEqual(raised.exception.category, "format")
        self.assert_nothing_archived()
    def test_terminal_control_characters_in_text_are_preserved_as_data(self):
        self.publish({"bi": "line\x1b[31mred\x1b[0m\n"})
        result = self.run_archive(FakeTransport(self.page / "diagnostics"))
        document = self.read_manifest(result["destination"])
        bi = next(f for f in document["files"] if "-bi-" in f["name"])
        page = Path(result["destination"]) / bi["name"]
        self.assertIn("\\u001b", page.read_text(), "controls остаются данными, не рендерятся")
        self.assertNotIn(b"\x1b", page.read_bytes(), "сырой ESC экранирован JSON-ом")

    # --- credentials
    def write_credentials(self, origin="https://lab-ctl.example.test:8443", password="synthetic-page\n",
                          extra=None, mode=0o600):
        directory = self.root / "creds"
        directory.mkdir(mode=0o700, exist_ok=True)
        password_file = directory / "page-password"
        password_file.write_text(password)
        password_file.chmod(0o600)
        ca = directory / "ca.pem"
        ca.write_text("-----BEGIN CERTIFICATE-----\nsynthetic\n-----END CERTIFICATE-----\n")
        document = {"origin": origin, "ca_file": str(ca), "password_file": str(password_file)}
        if extra:
            document.update(extra)
        path = directory / "diagnostics.json"
        path.write_text(json.dumps(document))
        path.chmod(mode)
        return path

    def test_load_credentials_accepts_valid_private_file(self):
        path = self.write_credentials()
        credentials = archiver.load_credentials(str(path))
        self.assertEqual(credentials.origin, "https://lab-ctl.example.test:8443")
        self.assertEqual(credentials.password(), "synthetic-page")

    def test_load_credentials_refuses_unsafe_config(self):
        cases = {
            "http": {"origin": "http://lab-ctl.example.test"},
            "userinfo": {"origin": "https://user:pw@lab-ctl.example.test"},
            "path": {"origin": "https://lab-ctl.example.test/diagnostics"},
            "relative password file": {"password_file": "relative/page-password"},
            "extra field": {"unexpected": 1},
            "password value inline": {"password": "must-not-be-accepted"},
            "missing ca": {"ca_file": "/nonexistent/ca.pem"},
        }
        for label, extra in cases.items():
            with self.subTest(label=label):
                path = self.write_credentials(extra=extra)
                with self.assertRaises(archiver.ArchiveError) as raised:
                    archiver.load_credentials(str(path))
                self.assertEqual(raised.exception.category, "config")
        path = self.write_credentials(mode=0o644)
        with self.assertRaises(archiver.ArchiveError) as raised:
            archiver.load_credentials(str(path))
        self.assertEqual(raised.exception.category, "config")
        # файл пароля с широкими правами: конфиг читается, но пароль из него не принимается
        path = self.write_credentials()
        (self.root / "creds" / "page-password").chmod(0o644)
        with self.assertRaises(archiver.ArchiveError) as raised:
            archiver.load_credentials(str(path)).password()
        self.assertEqual(raised.exception.category, "config")

    def test_archive_refuses_bad_assignment_or_sha_before_network(self):
        transport = FakeTransport(self.page / "diagnostics")
        for assignment, sha in (("BAD ID", SHA), (ASSIGNMENT, "short"), (ASSIGNMENT, "g" * 40)):
            with self.subTest(assignment=assignment, sha=sha):
                with self.assertRaises(archiver.ArchiveError) as raised:
                    self.run_archive(transport, assignment=assignment, sha=sha)
                self.assertEqual(raised.exception.category, "config")
        self.assertEqual(transport.calls, [])

    def test_output_parent_refuses_symlink_and_wrong_mode(self):
        self.publish()
        # каталог не 0700
        self.parent.chmod(0o755)
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertEqual(raised.exception.category, "publish")
        self.parent.chmod(0o700)
        # assignment dir подменён symlink
        link = self.parent / ASSIGNMENT
        link.symlink_to(self.page)
        with self.assertRaises(archiver.ArchiveError) as raised:
            self.run_archive(FakeTransport(self.page / "diagnostics"))
        self.assertEqual(raised.exception.category, "publish")
        self.assertTrue(link.is_symlink(), "symlink не разыменовывается и не удаляется")


if __name__ == "__main__":
    unittest.main()
