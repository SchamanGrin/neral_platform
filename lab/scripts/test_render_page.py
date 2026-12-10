"""Тесты рендерера статической страницы задания (#37 блок 2a): только синтетические фикстуры.

Проверяется: страница собирается из state runtime и state задания Gitea и содержит реквизиты
кандидата; на страницу и в stdout не попадают платформенные секреты (загрузчик, Postgres, ключи
Airflow, bcrypt-хеш и пароль самой страницы); значения экранируются; реквизиты не попадают в URL;
статус деплоя показывается честно (нет файла — «ещё не выполнялся»); небезопасный/неполный вход —
отказ. Сеть, Docker, БД и кандидатский код не используются.

Запуск: python3 -m unittest discover -s lab/scripts -p 'test_*.py'
"""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import activate_solution  # noqa: E402
import gitea_api  # noqa: E402
import render_page  # noqa: E402

ASSIGNMENT = "larch-01"
GITEA_URL = "https://gitea.example.test"
# Синтетические значения: настоящие реквизиты в тестах не используются.
PAGE_PASSWORD = "page-pw-synthetic"
CANDIDATE_PW = "ch-candidate-synthetic"
AIRFLOW_LOGIN = "cand-larch-01"
AIRFLOW_PW = "airflow-synthetic"
GITEA_LOGIN = gitea_api.candidate_username(ASSIGNMENT)
GITEA_PW = "gitea-candidate-synthetic"
LOADER_PW = "loader-synthetic-must-not-leak"
POSTGRES_PW = "postgres-synthetic-must-not-leak"
FERNET = "fernet-synthetic-must-not-leak"
SECRET_KEY = "webserver-secret-must-not-leak"
BCRYPT = "$2y$05$bcryptsyntheticmustnotleak"
ATTEMPTED = "b" * 40
DEPLOYED = "a" * 40


def q(value):
    """Значение secret.env — в single quotes (так пишет lab.sh init)."""
    return "'%s'" % value


class RenderPageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-page-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.state = self.tmp / "state"
        self.out = self.state / "page"
        self.out.mkdir(parents=True)
        self.state.chmod(0o700)
        self.out.chmod(0o700)
        (self.state / "secret.env").write_text(
            "POSTGRES_PASSWORD=%s\nAIRFLOW_FERNET_KEY=%s\nAIRFLOW_WEBSERVER_SECRET_KEY=%s\n"
            "AIRFLOW_USERNAME=%s\nAIRFLOW_PASSWORD=%s\nAIRFLOW_ROLE=User\n"
            "CLICKHOUSE_CANDIDATE_PASSWORD=%s\nCLICKHOUSE_LOADER_PASSWORD=%s\n"
            "LAB_BASIC_AUTH_USER=candidate\nLAB_BASIC_AUTH_HASH=%s\n"
            % (q(POSTGRES_PW), q(FERNET), q(SECRET_KEY), AIRFLOW_LOGIN, q(AIRFLOW_PW),
               q(CANDIDATE_PW), q(LOADER_PW), q(BCRYPT)), encoding="utf-8")
        (self.state / "secret.env").chmod(0o600)
        (self.state / "page-password").write_text(PAGE_PASSWORD + "\n", encoding="utf-8")
        (self.state / "page-password").chmod(0o600)
        self.gitea_state = self.tmp / "gitea" / (ASSIGNMENT + ".json")
        self.gitea_state.parent.mkdir()
        self.gitea_state.parent.chmod(0o700)
        self.gitea_state.write_text(json.dumps({
            "assignment": ASSIGNMENT, "user": GITEA_LOGIN, "password": GITEA_PW,
            "phase": "ready", "template": {"README.md": "0" * 64},
        }), encoding="utf-8")
        self.gitea_state.chmod(0o600)
        self.task = self.tmp / "README.md"
        self.task.write_text("# Задание\n\nБизнес-запрос заказчика.\n\n- выручка\n- источники\n",
                             encoding="utf-8")

    def render(self, *extra, **kwargs):
        args = ["--state", kwargs.get("state", str(self.state)),
                "--gitea-state", kwargs.get("gitea_state", str(self.gitea_state)),
                "--gitea-url", kwargs.get("gitea_url", GITEA_URL),
                "--task", kwargs.get("task", str(self.task)),
                "--out", kwargs.get("out", str(self.out)), *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = render_page.main(args)
        self.output = out.getvalue() + err.getvalue()
        return code

    def page(self):
        return (self.out / render_page.PAGE_FILE).read_text(encoding="utf-8")

    def test_separate_credential_artifact_is_private_and_allowlisted(self):
        self.assertEqual(self.render(), 0)
        path = self.out / "candidate-credentials.json"
        credentials = json.loads(path.read_text())
        self.assertEqual(set(credentials), set(render_page.SECRET_FIELDS) |
                         {"GITEA_USERNAME", "GITEA_PASSWORD", "GITEA_REPOSITORY_URL"})
        self.assertEqual(credentials["GITEA_PASSWORD"], GITEA_PW)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for value in (LOADER_PW, POSTGRES_PW, FERNET, SECRET_KEY, BCRYPT, PAGE_PASSWORD):
            self.assertNotIn(value, path.read_text())
        caddy = (Path(__file__).resolve().parents[1] / "runtime/caddy/Caddyfile").read_text()
        self.assertIn(':8080 {\n\timport lab_auth', caddy)
        self.assertIn('handle /candidate-credentials.json {', caddy)
        self.assertIn('header Cache-Control "no-store"', caddy)
        self.assertNotIn('candidate-credentials', caddy.split(':8081 {')[1])

    def test_failed_credential_publication_preserves_previous_private_file(self):
        self.assertEqual(self.render(), 0)
        path = self.out / "candidate-credentials.json"
        previous = path.read_bytes()
        with mock.patch.object(render_page.os, "replace", side_effect=OSError("synthetic")):
            self.assertEqual(self.render(), 2)
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()),
                         ["candidate-credentials.json", render_page.PAGE_FILE])

    def test_page_has_candidate_credentials_links_and_database(self):
        self.assertEqual(self.render(), 0)
        page = self.page()
        for value in (CANDIDATE_PW, AIRFLOW_LOGIN, AIRFLOW_PW, GITEA_LOGIN, GITEA_PW):
            self.assertIn(value, page, "реквизит кандидата не попал на страницу")
        self.assertIn("larch_valley", page, "на странице нет базы данных задания")
        self.assertIn("git clone %s/assignments/%s.git" % (GITEA_URL, ASSIGNMENT), page)
        self.assertIn("git push origin main", page, "нет инструкции clone/push")
        # ссылки на сервисы — относительные (не зависят от адреса прокси и без реквизитов в URL);
        # ClickHouse открывается встроенным Play, а не «голым» HTTP-префиксом
        for href in ('href="/clickhouse/play"', 'href="/airflow/"', 'href="/bi/"'):
            self.assertIn(href, page)
        self.assertNotIn('href="/clickhouse/"', page, "голый HTTP-префикс ClickHouse — не вход для клика")
        # проверка доступа: где вводить реквизиты ClickHouse и какой запрос выполнить
        self.assertIn("SELECT count() FROM larch_valley.fact_sale", page)
        self.assertIn("candidate</code>", page, "на странице не сказано, какого пользователя вводить в Play")
        self.assertIn("X-ClickHouse-User", page, "нет способа подключиться из кода/скрипта")
        self.assertIn("Бизнес-запрос заказчика.", page, "текст задания не попал на страницу")
        self.assertIn("<li>выручка</li>", page, "список задания не отрендерен")
        # файл страницы — 0600, атомарная замена (временных файлов не осталось)
        self.assertEqual(stat.S_IMODE((self.out / render_page.PAGE_FILE).stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()),
                         ["candidate-credentials.json", render_page.PAGE_FILE])

    def test_platform_secrets_and_page_password_never_reach_page_or_stdout(self):
        """Отрицательная проверка по фактическим значениям: на странице только реквизиты кандидата."""
        self.assertEqual(self.render(), 0)
        page = self.page()
        for secret in (LOADER_PW, POSTGRES_PW, FERNET, SECRET_KEY, BCRYPT, PAGE_PASSWORD):
            self.assertNotIn(secret, page, "платформенный секрет на странице кандидата")
            self.assertNotIn(secret, self.output, "секрет напечатан")
        self.assertIn("index.html", self.output, "stdout не сообщает путь страницы")

    def test_values_are_html_escaped_and_no_credentials_in_urls(self):
        self.task.write_text("# Задание\n\n<script>alert('x')</script> и <b>жирный</b>\n",
                             encoding="utf-8")
        self.assertEqual(self.render(), 0)
        page = self.page()
        self.assertNotIn("<script>", page, "текст задания не экранирован")
        self.assertIn("&lt;script&gt;", page)
        # реквизиты — только отдельными полями, в URL их нет (нет схемы user:password@)
        self.assertNotRegex(page, r"://[^/\s]+:[^/\s]+@")
        self.assertNotIn(CANDIDATE_PW + "@", page)
        self.assertNotIn(GITEA_PW + "@", page)

    def test_task_markdown_is_rendered_without_losing_text(self):
        """Текст задания — обычный markdown кандидатского README: заголовки, списки с переносами строк,
        цитата, блок кода и инлайн-код читаются на странице (без внешних зависимостей и шаблонизатора)."""
        self.task.write_text(
            "# Заголовок\n\n"
            "> запрос заказчика\n> второй строкой\n\n"
            "- первый пункт с `кодом`\n  и его продолжение на другой строке\n- второй пункт\n\n"
            "~~~bash\ngit push origin main\n~~~\n", encoding="utf-8")
        self.assertEqual(self.render(), 0)
        page = self.page()
        self.assertIn("<h2>Заголовок</h2>", page)
        self.assertIn("<blockquote>запрос заказчика второй строкой</blockquote>", page)
        self.assertIn("<li>первый пункт с <code>кодом</code> и его продолжение на другой строке</li>",
                      page)
        self.assertIn("<li>второй пункт</li>", page)
        self.assertIn("<pre>git push origin main</pre>", page)
        self.assertNotIn("~~~", page, "маркер блока кода попал на страницу")

    def test_real_task_precedes_infrastructure_without_duplicate_readme(self):
        template = Path(__file__).resolve().parents[1] / "template" / "larch_valley"
        self.assertEqual(self.render(task=str(template / "README.md")), 0)
        page = self.page()
        ordered = ["Бизнес-запрос</h3>", "Что нужно сдать</h3>", "Срок и сдача</h3>",
                   "Краткий старт</h3>", "Clone и отправка изменений</h2>",
                   "Сервисы и доступы</h2>", "Статус деплоя</h2>",
                   "Диагностика и ограничения</h2>"]
        positions = [page.index(text) for text in ordered]
        self.assertEqual(positions, sorted(positions))
        for heading in ordered:
            self.assertEqual(page.count(heading), 1)
        self.assertNotIn("Что уже готово</h3>", page)
        self.assertNotIn("Структура репозитория</h3>", page)
        self.assertEqual(page.count("git clone "), 1)
        self.assertEqual(page.count("git push origin main"), 1)
        for path in ("README.md", "AGENTS.md", "docs/raw.md"):
            self.assertIn('href="%s/assignments/%s/src/branch/main/%s"' %
                          (GITEA_URL, ASSIGNMENT, path), page)
        self.assertIn("python3 bootstrap.py", page)
        self.assertIn("нет доверенного deadline", page)
        self.assertNotIn("<form", page)
        self.assertNotIn("<button", page)

    def test_markdown_links_and_tables_are_readable_and_safe(self):
        repository = GITEA_URL + "/assignments/" + ASSIGNMENT
        rendered = render_page.render_task(
            "| Путь | Смысл |\n| --- | :---: |\n"
            "| [raw](docs/raw.md) | `SQL` и **текст** |\n\n"
            '[safe](https://example.test/?x=1&y=2) [bad](javascript:alert) '
            '[parent](../private) [root](//evil.test) '
            '[credentials](https://user:password@example.test/) [empty](https://) '
            '[skill](.agents/skills/access/SKILL.md) '
            '[quote](https://example.test/\"onmouseover=\"bad) <script>\n', repository)
        self.assertIn('<table class="grid">', rendered)
        self.assertIn('<th>Путь</th>', rendered)
        self.assertIn('<td><code>SQL</code> и <strong>текст</strong></td>', rendered)
        self.assertIn('href="' + repository + '/src/branch/main/docs/raw.md"', rendered)
        self.assertIn('href="https://example.test/?x=1&amp;y=2"', rendered)
        self.assertNotIn("javascript:", rendered)
        self.assertNotIn('href="../', rendered)
        self.assertNotIn('href="//', rendered)
        self.assertNotIn("user:password", rendered)
        self.assertNotIn('href="https://"', rendered)
        self.assertIn('href="' + repository +
                      '/src/branch/main/.agents/skills/access/SKILL.md"', rendered)
        self.assertNotIn('"onmouseover="', rendered)
        self.assertNotIn('<script>', rendered)
        self.assertIn('&lt;script&gt;', rendered)
        self.assertNotIn("---", rendered)

    def test_deploy_status_uses_activation_state_fields(self):
        """Поля статуса — те же, что пишет активация (`activate_solution._base_state`): иначе
        реальный deploy.json давал бы на странице пустые SHA."""
        self.assertEqual(self.render(), 0)
        self.assertIn("Деплой этого задания ещё не выполнялся", self.page(),
                      "без файла статуса страница не должна выдавать деплой за выполненный")
        previous = {"deployed_sha": DEPLOYED, "deployed_at": "2026-12-06T09:00:00Z"}
        doc = activate_solution._base_state(previous, ASSIGNMENT, ATTEMPTED, ["bi"], "deploying",
                                            "bi_apply", False)
        self.assertEqual((doc["attempted_sha"], doc["deployed_sha"]), (ATTEMPTED, DEPLOYED))
        # сырого текста ошибки в state активации нет — даже если такой ключ появится, на страницу он не идёт
        doc["stderr"] = LOADER_PW
        deploy = self.tmp / "deploy.json"
        deploy.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.render("--deploy-status", str(deploy)), 0)
        page = self.page()
        for value in (ATTEMPTED, DEPLOYED, "deploying", "bi_apply"):
            self.assertIn(value, page, "поле state активации не показано: %s" % value)
        self.assertNotIn(LOADER_PW, page, "ключ вне allowlist статуса попал на страницу")
        self.assertNotIn("Деплой этого задания ещё не выполнялся", page)

    def test_refuses_missing_or_insecure_inputs(self):
        (self.state / "secret.env").write_text("AIRFLOW_USERNAME=candidate\n", encoding="utf-8")
        (self.state / "secret.env").chmod(0o600)
        self.assertEqual(self.render(), 2, "неполный secret.env должен быть отказом")
        # state задания Gitea с паролем кандидата обязан быть 0600
        (self.state / "secret.env").write_text(
            "AIRFLOW_USERNAME=%s\nAIRFLOW_PASSWORD=%s\nCLICKHOUSE_CANDIDATE_PASSWORD=%s\n"
            % (AIRFLOW_LOGIN, q(AIRFLOW_PW), q(CANDIDATE_PW)), encoding="utf-8")
        (self.state / "secret.env").chmod(0o600)
        self.gitea_state.chmod(0o644)
        self.assertEqual(self.render(), 2, "state задания с правами 0644 должен быть отказом")
        self.gitea_state.chmod(0o600)
        # реквизиты в адресе Gitea не допускаются
        self.assertEqual(self.render(gitea_url="https://user:secret@gitea.example.test"), 2)
        # каталога страницы нет — отказ, а не запись в произвольное место
        self.assertEqual(self.render(out=str(self.tmp / "missing")), 2)
        self.assertFalse((self.tmp / "missing").exists())

    def test_assignment_id_and_clickhouse_user_match_platform_contract(self):
        """Идентификатор задания и пользователь ClickHouse не выдуманы рендерером."""
        self.assertEqual(render_page.ASSIGNMENT_RE.pattern, gitea_api.ASSIGNMENT_RE.pattern)
        self.assertEqual(render_page.CLICKHOUSE_USER, "candidate")
        users_xml = (Path(__file__).resolve().parents[1] / "runtime" / "clickhouse" / "users.xml")
        self.assertIn("<%s>" % render_page.CLICKHOUSE_USER,
                      users_xml.read_text(encoding="utf-8"),
                      "пользователь ClickHouse на странице не совпадает с runtime")

    def test_reads_state_that_gitea_api_actually_writes(self):
        """Реквизиты берутся из того же state-файла, который пишет gitea_api (сеть не нужна)."""
        client = gitea_api.GiteaClient("https://gitea.example.test", "synthetic-admin-token")
        client._save_state({"assignment": ASSIGNMENT, "user": GITEA_LOGIN, "password": GITEA_PW,
                            "phase": "ready", "template": {}},
                           state_dir=str(self.gitea_state.parent))
        self.assertEqual(stat.S_IMODE(self.gitea_state.stat().st_mode), 0o600)
        self.assertEqual(self.render(), 0)
        self.assertIn(GITEA_PW, self.page(), "пароль из state gitea_api не попал на страницу")


if __name__ == "__main__":
    unittest.main()
