"""Проверка локального запуска на маленьком проекте без Discord и рабочих данных."""
import os
import shutil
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
        tools = Path(__file__).resolve().parents[1] / "tools"
        self.assertTrue((tools / "verify.py").is_file(), "Нет единой команды проверки")
        for script in ("verify.py", "check_syntax.py"):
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

    def verify(self):
        database = self.root / "live.sqlite"
        database.write_bytes(b"fixture")
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "tools/verify.py"], cwd=self.root,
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

    def test_version_syntax_and_unittest_failures_propagate(self):
        for name, bad in [
            ("README.md", "# LaFamily Bot — Python, версия 1.2.30"),
            ("CHANGELOG.md", "## 1.2.4\n\nНовая версия\n## 1.2.3\n\nСтарая"),
            ("CHANGELOG.md", "## 1.2.3"),
            ("main.py", "if True"),
            ("tests/test_example.py", "raise RuntimeError('ошибка теста')"),
        ]:
            with self.subTest(file=name):
                original = (self.root / name).read_text(encoding="utf-8")
                self.write(name, bad)
                self.assertNotEqual(self.verify().returncode, 0)
                self.write(name, original)
