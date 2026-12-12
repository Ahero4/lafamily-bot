"""Локальная проверка выпуска в отдельном каталоге. Бот и его настройки не запускаются."""
import hashlib
import os
import re
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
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


def check_version(root):
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = metadata.get("project", {}).get("version")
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


def run_tests():
    sys.addaudithook(guard)
    tests = unittest.defaultTestLoader.discover("tests")
    if not tests.countTestCases():
        raise SystemExit("Тесты не найдены")
    result = unittest.TextTestRunner(verbosity=0, buffer=True).run(tests)
    return 0 if result.wasSuccessful() else 1


def git_head():
    if not (ROOT / ".git").exists():
        return "без Git"
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def main():
    if sys.version_info < (3, 12):
        raise SystemExit("Нужен Python 3.12 или новее")
    head = git_head()
    with TemporaryDirectory(prefix="lf-") as directory:
        root = Path(directory).resolve()
        digest = snapshot(root)
        print(f"LaFamily Bot | HEAD={head} | SHA-256={digest}", flush=True)
        check_version(root)
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR") if key in os.environ}
        env.update(TEMP=str(root), TMP=str(root), TMPDIR=str(root),
                   DATABASE_PATH=str(root / "test.sqlite"), PYTHON_DOTENV_DISABLED="1")
        python = [sys.executable, "-I", "-B", "-X", "utf8"]
        subprocess.run([*python, "tools/check_syntax.py"], cwd=root, env=env, check=True)
        runner = "import sys; sys.path.insert(0, '.'); from tools.verify import run_tests; sys.exit(run_tests())"
        subprocess.run([*python, "-c", runner], cwd=root, env=env, check=True)
        if head != git_head() or digest != snapshot():
            raise SystemExit("Исходники изменились во время проверки. Повторите запуск.")
    print("LaFamily Bot | PASS")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"LaFamily Bot | FAIL | {error}") from error
