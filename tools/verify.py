"""Локальная проверка выпуска в отдельном каталоге. Бот и его настройки не запускаются."""
import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
import unittest
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit
from urllib.request import url2pathname


ROOT = Path(__file__).resolve().parents[1]
# В снимке только исходники, ресурсы, тестовые данные и документация проекта.
INPUTS = (
    "*.py", "lafamily/**/*.py", "tests/**/*.py", "tools/**/*.py",
    "lafamily/modules/prices/limits.json", "lafamily/assets/menu/*.jpg", "tests/fixtures/*.txt",
    "pyproject.toml", "requirements.txt", "Dockerfile", ".dockerignore", ".gitignore",
    "CHANGELOG.md", "README.md", "PROJECT_MEMORY.md", "roadmap.md", "TASK-TRACKER.md",
    "ARCHITECTURE.md", "docs/*.md",
)


def snapshot(destination=None):
    digest = hashlib.sha256()
    for path in sorted(path for pattern in INPUTS for path in ROOT.glob(pattern)):
        if path.resolve() != path:
            raise ValueError(f"Недопустимая ссылка в снимке: {path.relative_to(ROOT)}")
        name = path.relative_to(ROOT)
        data = path.read_bytes()
        digest.update(name.as_posix().encode() + b"\0" + hashlib.sha256(data).digest())
        if destination:
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return digest.hexdigest()


def check_version(root, version):
    notes = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    versions = re.findall(r"^## (\d+\.\d+\.\d+)$", notes, re.MULTILINE)
    if not versions or versions[0] != version or versions.count(version) != 1:
        raise ValueError(f"В начале CHANGELOG.md ожидается единственный раздел {version}")
    if not notes.partition(f"## {version}\n")[2].partition("\n## ")[0].strip():
        raise ValueError(f"Нет описания выпуска {version} в CHANGELOG.md")
    heading = (root / "README.md").read_text(encoding="utf-8").partition("\n")[0]
    if heading != f"# LaFamily Bot — Python, версия {version}":
        raise ValueError(f"В заголовке README.md ожидается версия {version}")
    print(f"Версия {version} OK", flush=True)


def guard(event, args):
    if event == "sqlite3.connect":
        database = os.fsdecode(args[0])
        if database.startswith("file:"):
            uri = urlsplit(database)
            if uri.netloc:
                raise PermissionError("Удалённый путь SQLite запрещён")
            database = url2pathname(uri.path)
        if database != ":memory:" and not Path(database).resolve().is_relative_to(ROOT):
            raise PermissionError("Для тестов разрешена только временная SQLite")
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"):
        # asyncio в Windows использует локальную пару сокетов для пробуждения цикла событий.
        if event == "socket.connect" and os.name == "nt" and args[1][0] == "127.0.0.1":
            return
        raise PermissionError("Внешние подключения при проверке запрещены")


class ReportResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []

    def startTest(self, test):
        super().startTest(test)
        self.started = perf_counter()
        self.status = "fail"

    def addSuccess(self, test):
        super().addSuccess(test)
        self.status = "pass"

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.status = "skip"

    def stopTest(self, test):
        self.records.append({
            # Переопределённый id() может содержать значения параметров теста.
            "name": unittest.TestCase.id(test), "status": self.status,
            "durationMs": round((perf_counter() - self.started) * 1000, 3),
        })
        super().stopTest(test)


def declared_tests(top):
    """Сверяем исходники с фактическим запуском, даже если discover пропустил пакет."""
    for path in sorted((ROOT / "tests").rglob("*.py")):
        module = ".".join(path.relative_to(top).with_suffix("").parts)
        tree = ast.parse(path.read_bytes(), filename=str(path))
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef):
                continue
            for node in cls.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                    yield f"{module}.{cls.name}.{node.name}"


def run_tests():
    from tools.function_coverage import FunctionCoverage

    sys.addaudithook(guard)
    with FunctionCoverage(ROOT) as coverage:
        top = ROOT if (ROOT / "tests" / "__init__.py").exists() else ROOT / "tests"
        expected = Counter(declared_tests(top))
        tests = unittest.defaultTestLoader.discover("tests", top_level_dir=str(top))
        result = unittest.TextTestRunner(verbosity=0, buffer=True, resultclass=ReportResult).run(tests)
    actual = Counter(row["name"] for row in result.records)
    if not actual:
        print("Тесты не найдены", file=sys.stderr)
    for name in sorted((expected - actual) | (actual - expected)):
        print(f"Расхождение набора тестов: {name}", file=sys.stderr)
    passed = (result.wasSuccessful() and not result.skipped and actual == expected and result.testsRun > 0
              and all(row["status"] == "pass" for row in result.records))
    report = {"tests": result.records, "coverage": coverage.report()}
    (ROOT / "results.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return 0 if passed else 1


def git_head():
    if not (ROOT / ".git").exists():
        return "без Git"
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def verify(report):
    if sys.version_info < (3, 12):
        raise SystemExit("Нужен Python 3.12 или новее")
    head = git_head()
    with TemporaryDirectory(prefix="lf-") as directory:
        root = Path(directory).resolve()
        digest = snapshot(root)
        print(f"LaFamily Bot | HEAD={head} | SHA-256={digest}", flush=True)
        metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        version = metadata.get("project", {}).get("version")
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError("В pyproject.toml ожидается номер версии X.Y.Z")
        report["version"] = version
        check_version(root, version)
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR") if key in os.environ}
        env.update(TEMP=str(root), TMP=str(root), TMPDIR=str(root),
                   DATABASE_PATH=str(root / "test.sqlite"), PYTHON_DOTENV_DISABLED="1")
        python = [sys.executable, "-I", "-B", "-X", "utf8"]
        subprocess.run([*python, "tools/check_syntax.py"], cwd=root, env=env, check=True)
        runner = "import sys; sys.path.insert(0, '.'); from tools.verify import run_tests; sys.exit(run_tests())"
        process = subprocess.run([*python, "-c", runner], cwd=root, env=env)
        results = root / "results.json"
        if results.is_file() or process.returncode == 0:
            report.update(json.loads(results.read_text(encoding="utf-8")))
        process.check_returncode()
        if head != git_head() or digest != snapshot():
            raise SystemExit("Исходники изменились во время проверки. Повторите запуск.")
    report["status"] = "pass"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="Создать новый JSON с результатами и покрытием функций")
    args = parser.parse_args()
    report = {"status": "fail", "version": None, "tests": [],
              "coverage": {"total": 0, "covered": 0, "uncovered": []}}
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
    # Резервируем имя до прогона без перезаписи файлов и без перехода по ссылке.
    with args.report.open("x", encoding="utf-8") if args.report else nullcontext() as output:
        try:
            verify(report)
        finally:
            if output:
                json.dump(report, output, ensure_ascii=False, indent=2)
                output.write("\n")
    print("LaFamily Bot | PASS")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"LaFamily Bot | FAIL | {error}") from error
