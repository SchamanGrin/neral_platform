"""Локальные тесты платформенного entrypoint-а ВМ (`lab_dispatch.py`, #37 блок 2b).

Настоящие Docker, Airflow, ClickHouse, SSH и ВМ не участвуют: `lab.sh` подменяется инертным
fake-скриптом, активация и рендер — настоящие платформенные функции на временной ФС. Проверяется
документ задания (allowlist полей), путь «release → активация → страница» и честный статус отказа.
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import activate_solution  # noqa: E402
import lab_dispatch  # noqa: E402
import receive_solution  # noqa: E402

ASSIGNMENT = "larch-01"
SHA = "a" * 40
GITEA_URL = "https://gitea.example.test"
CANDIDATE_PW = "ch-candidate-synthetic"
AIRFLOW_PW = "airflow-synthetic"
TASK_TEXT = "# Задание\n\nБизнес-запрос заказчика.\n"

FAKE_LAB = r'''#!/usr/bin/env python3
"""Инертный fake lab.sh: журнал вызовов и заданный код; к Docker не обращается."""
import json
import os
import sys

base = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(base, "lab-config.json"), encoding="utf-8") as handle:
    config = json.load(handle)
argv = sys.argv[1:]
with open(os.path.join(base, "lab-calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv}) + "\n")
sys.exit(int(config.get(argv[0] if argv else "", {}).get("exit", 0)))
'''


def _mkdir(path, mode):
    missing = []
    current = Path(path)
    while not current.exists():
        missing.append(current)
        current = current.parent
    for item in reversed(missing):
        item.mkdir()
        os.chmod(item, mode)
    os.chmod(path, mode)


def _write(path, data, mode):
    Path(path).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    os.chmod(path, mode)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lab-dispatch-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.chmod(self.tmp, 0o700)
        self.release_root = self.tmp / "solutions"
        _mkdir(self.release_root, 0o700)
        self.runtime = self.tmp / "runtime"
        _mkdir(self.runtime, 0o700)
        self.lab_state = self.runtime / "state"
        _mkdir(self.lab_state, 0o700)
        self.page_dir = self.lab_state / "page"
        _mkdir(self.page_dir, 0o700)
        _write(self.runtime / "lab.sh", FAKE_LAB, 0o755)
        _write(self.runtime / "compose.yml", "services: {}\n", 0o644)
        _write(self.lab_state / "base.env", "LAB_SOLUTION_DAGS=/nonexistent\n", 0o600)
        _write(self.lab_state / "secret.env",
               "AIRFLOW_USERNAME=candidate\nAIRFLOW_PASSWORD='%s'\n"
               "CLICKHOUSE_CANDIDATE_PASSWORD='%s'\nCLICKHOUSE_LOADER_PASSWORD='loader-must-not-leak'\n"
               % (AIRFLOW_PW, CANDIDATE_PW), 0o600)
        self.state_dir = self.tmp / "deploy-state"
        _mkdir(self.state_dir, 0o700)
        self.configure_lab({})
        self.paths = lab_dispatch.Paths(release_root=str(self.release_root),
                                        runtime_dir=str(self.runtime),
                                        lab_state=str(self.lab_state),
                                        state_dir=str(self.state_dir),
                                        page_dir=str(self.page_dir))

    def configure_lab(self, config):
        _write(self.runtime / "lab-config.json", json.dumps(config), 0o600)

    def lab_calls(self):
        path = self.runtime / "lab-calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line)["argv"] for line in path.read_text(encoding="utf-8").splitlines()]

    def make_release(self, sha, files):
        assignment_dir = self.release_root / ASSIGNMENT
        if not assignment_dir.exists():
            _mkdir(assignment_dir, 0o700)
        release = assignment_dir / sha
        _mkdir(release, 0o700)
        items = []
        for rel, data in sorted(files.items()):
            raw = data if isinstance(data, bytes) else data.encode("utf-8")
            _mkdir((release / rel).parent, 0o700)
            _write(release / rel, raw, 0o600)
            items.append({"path": rel, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        total = sum(item["size"] for item in items)
        _write(release / receive_solution.MANIFEST_NAME,
               receive_solution._manifest_bytes({"assignment_id": ASSIGNMENT, "commit": sha,
                                                 "files": items, "total_bytes": total,
                                                 "total_files": len(items)}), 0o600)
        return release

    def document(self, sha=SHA, **page):
        page_fields = {"assignment": ASSIGNMENT, "user": "cand-larch-01", "password": CANDIDATE_PW,
                       "gitea_url": GITEA_URL, "task": TASK_TEXT}
        page_fields.update(page)
        return {"assignment_id": ASSIGNMENT, "sha": sha, "components": ["bi"], "page": page_fields}

    def run_dispatch(self, document):
        stdin = io.BytesIO(json.dumps(document).encode("utf-8"))
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = lab_dispatch.main(["deploy"], paths=self.paths, stdin=stdin, stdout=stdout)
        return code, stdout.getvalue(), stderr.getvalue()

    def state_doc(self):
        return json.loads((self.state_dir / ASSIGNMENT / "deploy.json").read_text(encoding="utf-8"))


class DeployPathTest(Fixture):
    def test_activation_and_page_update_use_platform_components(self):
        self.make_release(SHA, {"bi/api/main.py": "print('bi')\n",
                                "bi/frontend/index.html": "<div id='root'></div>\n"})
        code, out, err = self.run_dispatch(self.document())
        self.assertEqual(code, 0, err)
        ack = json.loads(out)
        self.assertEqual(ack["status"], "deployed")
        self.assertEqual((ack["assignment_id"], ack["sha"], ack["attempted_sha"]),
                         (ASSIGNMENT, SHA, SHA))
        self.assertEqual(ack["deployed_sha"], SHA)
        self.assertEqual(ack["page"], "written")
        # активация — штатные lab.sh health и bi-deploy из опубликованного release (первый деплой)
        commands = [argv[0] for argv in self.lab_calls()]
        self.assertEqual(commands, ["health", "bi-deploy", "health"])
        bi_deploy = self.lab_calls()[1]
        self.assertEqual(bi_deploy[1], str(self.release_root / ASSIGNMENT / SHA / "bi"))
        self.assertEqual(self.state_doc()["deployed_sha"], SHA)
        page = (self.page_dir / "index.html").read_text(encoding="utf-8")
        for value in (CANDIDATE_PW, SHA, "Бизнес-запрос заказчика."):
            self.assertIn(value, page, "страница не показывает: %s" % value)
        self.assertNotIn("loader-must-not-leak", page, "платформенный пароль попал на страницу")
        self.assertNotIn("loader-must-not-leak", out + err)
        self.assertNotIn(CANDIDATE_PW, out + err, "реквизит напечатан в ack")

    def test_activation_failure_is_reported_without_claiming_success(self):
        self.make_release(SHA, {"bi/api/main.py": "print('bi')\n"})
        self.configure_lab({"bi-deploy": {"exit": 3}})
        code, out, err = self.run_dispatch(self.document())
        self.assertEqual(code, 0, "известный отказ активации — это валидный ack, а не обрыв")
        ack = json.loads(out)
        self.assertEqual(ack["status"], "failed")
        self.assertEqual(ack["attempted_sha"], SHA)
        self.assertIsNone(ack["deployed_sha"])
        self.assertEqual(ack["step"], "bi_deploy")
        self.assertEqual(ack["page"], "written", "страница должна показать неудачную попытку")
        page = (self.page_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn(SHA, page)
        self.assertIn("deploy_failed", page)
        self.assertNotIn("loader-must-not-leak", page + out + err)

    def test_document_is_allowlisted_before_any_mutation(self):
        self.make_release(SHA, {"bi/api/main.py": "print('bi')\n"})
        invalid = []
        extra = self.document()
        extra["components_from_repository"] = ["dags"]
        invalid.append(extra)
        invalid.append(self.document(assignment="other-01"))
        invalid.append(self.document(user="user\nroot"))
        invalid.append(self.document(gitea_url="https://user:pw@gitea.example.test"))
        invalid.append(dict(self.document(), sha="HEAD"))
        invalid.append(dict(self.document(), components=["dags", "dags"]))
        invalid.append(dict(self.document(), components=["airflow"]))
        missing = self.document()
        del missing["page"]["task"]
        invalid.append(missing)
        for document in invalid:
            code, out, err = self.run_dispatch(document)
            self.assertEqual(code, 2, "документ принят: %r" % document)
            self.assertEqual(out, "")
            self.assertIn("отказ:", err)
        self.assertEqual(self.lab_calls(), [], "активация запущена по недопустимому документу")
        self.assertFalse((self.page_dir / "index.html").exists())
        self.assertFalse((self.state_dir / ASSIGNMENT).exists(), "state активации создан")

    def test_oversized_document_and_duplicate_keys_are_refused(self):
        for raw in (b'{"assignment_id": "a", "assignment_id": "b"}',
                    b"{" + b"x" * (lab_dispatch.MAX_DOCUMENT_BYTES + 10) + b"}"):
            stdin = io.BytesIO(raw)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                code = lab_dispatch.main(["deploy"], paths=self.paths, stdin=stdin,
                                         stdout=stdout)
            self.assertEqual(code, 2)
            self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(self.lab_calls(), [])

    def test_page_is_rendered_from_deploy_state_of_activation(self):
        """Страница читает ровно текущие поля state активации (`_base_state`), а не свой формат."""
        self.make_release(SHA, {"bi/api/main.py": "print('bi')\n"})
        self.run_dispatch(self.document())
        state = self.state_doc()
        for field in ("attempted_sha", "deployed_sha", "status", "step", "attempted_at",
                      "deployed_at"):
            self.assertIn(field, state)
        page = (self.page_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn(state["attempted_at"], page)
        self.assertIn(state["deployed_at"], page)
        self.assertEqual(stat.S_IMODE((self.page_dir / "index.html").stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
