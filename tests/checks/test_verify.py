"""Проверка локального запуска на маленьком проекте без Discord и рабочих данных."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class VerifyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "tools").mkdir()
        (self.root / "tests").mkdir()
        tools = Path(__file__).resolve().parents[2] / "tools"
        self.assertTrue((tools / "verify.py").is_file(), "Нет единой команды проверки")
        for script in ("verify.py", "check_syntax.py", "function_coverage.py"):
            shutil.copyfile(tools / script, self.root / "tools" / script)
        self.write("pyproject.toml", '[project]\nversion = "1.2.3"\n')
        self.write("README.md", "# LaFamily Bot — Python, версия 1.2.3\n")
        self.write("CHANGELOG.md", "## 1.2.3\n\nТестовая версия\n")
        self.write(".env", "DISCORD_TOKEN=fixture")
        self.write("main.py", "raise RuntimeError('Запускать приложение нельзя')")
        self.write("tests/test_example.py", """
import os
import sys
import unittest
from pathlib import Path

class Example(unittest.TestCase):
    def test_isolated(self):
        self.assertNotIn("DISCORD_TOKEN", os.environ)
        self.assertFalse(Path(".env").exists())
        self.assertFalse(Path(os.environ["DATABASE_PATH"]).exists())
        with self.assertRaises(PermissionError):
            sys.audit("socket.connect", None, ("example.invalid", 443))
        with self.assertRaises(PermissionError):
            sys.audit("sqlite3.connect", (Path.cwd().parent / "outside.sqlite").as_uri())
""")

    def write(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def verify(self, *args):
        database = self.root / "live.sqlite"
        database.write_bytes(b"fixture")
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "tools/verify.py", *args], cwd=self.root,
            env={**os.environ, "DATABASE_PATH": str(database), "DISCORD_TOKEN": "fixture"},
            encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.assertEqual(database.read_bytes(), b"fixture")
        return result

    def test_clean_run_reports_snapshot_without_starting_bot(self):
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertRegex(result.stdout, r"SHA-256=[a-f0-9]{64}")
        self.assertIn("Ran 1 test", result.stdout)

    def test_existing_database_and_link_are_never_overwritten_by_report(self):
        database = self.root / "fixture.sqlite"
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE reports (id INTEGER PRIMARY KEY)")
        finally:
            connection.close()
        original = database.read_bytes()
        link = self.root / "report.json"
        try:
            link.symlink_to(database)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            # В Windows без права на символьные ссылки используем другое имя того же файла.
            try:
                link.hardlink_to(database)
            except PermissionError:
                link = self.root / "tests" / ".." / database.name
        for path in (database, link):
            with self.subTest(path=path.name):
                result = self.verify("--report", path)
                self.assertEqual(database.read_bytes(), original)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(path.samefile(database))

    def test_report_for_archive_includes_only_results_and_uncalled_functions(self):
        (self.root / "lafamily").mkdir()
        self.write("lafamily/example.py", """
class Example:
    @staticmethod
    async def called():
        return "fixture-secret"
    def unused(self):
        pass
""")
        self.write("main.py", "def main(): pass\nraise RuntimeError('Не запускать')\n")
        self.write("tests/test_example.py", """
import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from lafamily.example import Example

class WorkerTests(unittest.TestCase):
    def test_worker(self):
        with ThreadPoolExecutor(1) as pool:
            self.assertEqual(pool.submit(asyncio.run, Example.called()).result(), "fixture-secret")
""")
        result = self.verify("--report", "result.json")
        self.assertEqual(result.returncode, 0, result.stdout)
        path = self.root / "result.json"
        self.assertTrue(path.is_file(), "Нет отчёта --report")
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn("fixture-secret", raw)
        report = json.loads(raw)
        self.assertEqual((report["status"], report["version"]), ("pass", "1.2.3"))
        test, = report["tests"]
        self.assertTrue(test["name"].endswith("test_example.WorkerTests.test_worker"))
        self.assertEqual(test["status"], "pass")
        self.assertGreaterEqual(test["durationMs"], 0)
        self.assertEqual(report["coverage"], {
            "total": 3, "covered": 1, "uncovered": [
                {"file": "lafamily/example.py", "line": 6, "name": "Example.unused"},
                {"file": "main.py", "line": 1, "name": "main"},
            ],
        })

    def test_missed_skipped_empty_or_failed_tests_cannot_give_a_green_report(self):
        area = self.root / "tests" / "area"
        area.mkdir()
        self.write("tests/area/test_nested.py", """
import unittest

class Nested(unittest.TestCase):
    def test_control(self):
        pass
""")
        # Отсутствие __init__.py скрывает весь набор при unittest discover.
        self.assertNotEqual(self.verify("--report", "missing.json").returncode, 0)
        self.write("tests/area/__init__.py", "")
        self.assertEqual(self.verify("--report", "restored.json").returncode, 0)
        for action, expected in (("self.skipTest('private')", "skip"), ("self.fail('private')", "fail")):
            with self.subTest(expected=expected):
                self.write("tests/test_example.py", f"""
import unittest

class Other(unittest.TestCase):
    def test_action(self):
        {action}
""")
                path = self.root / f"{expected}.json"
                result = self.verify("--report", path)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                raw = path.read_text(encoding="utf-8")
                self.assertNotIn("private", raw)
                report = json.loads(raw)
                self.assertEqual(report["status"], "fail")
                self.assertCountEqual([row["status"] for row in report["tests"]], [expected, "pass"])
        self.write("tests/test_example.py", "")
        self.write("tests/area/test_nested.py", "")
        self.assertNotEqual(self.verify("--report", "result.json").returncode, 0)
        self.assertEqual(json.loads((self.root / "result.json").read_text(encoding="utf-8"))["status"], "fail")

    def test_version_syntax_and_unittest_failures_propagate(self):
        for index, (name, bad) in enumerate([
            ("README.md", "# LaFamily Bot — Python, версия 1.2.30"),
            ("CHANGELOG.md", "## 1.2.4\n\nНовая версия\n## 1.2.3\n\nСтарая"),
            ("CHANGELOG.md", "## 1.2.3"),
            ("main.py", "if True"),
            ("tests/test_example.py", "raise RuntimeError('ошибка теста')"),
        ]):
            with self.subTest(file=name):
                original = (self.root / name).read_text(encoding="utf-8")
                self.write(name, bad)
                path = self.root / f"{index}.json"
                result = self.verify("--report", path)
                self.write(name, original)
                self.assertNotEqual(result.returncode, 0)
                report = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual((report["status"], report["version"]), ("fail", "1.2.3"))

    def test_report_uses_declared_test_names_even_when_id_includes_data(self):
        self.write("tests/test_example.py", """
import unittest

class Private(unittest.TestCase):
    def id(self):
        return "sensitive-id"
    def test_example(self):
        pass
""")
        result = self.verify("--report", "result.json")
        raw = (self.root / "result.json").read_text(encoding="utf-8")
        self.assertNotIn("sensitive-id", raw)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(raw)["tests"][0]["name"], "test_example.Private.test_example")
