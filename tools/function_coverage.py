"""Учёт первого входа в именованные функции бота и утилит запуска."""
import ast
import sys
from pathlib import Path


class FunctionIndex(ast.NodeVisitor):
    def __init__(self, path: Path, root: Path):
        self.path = path
        self.relative = path.relative_to(root).as_posix()
        self.scope = []
        self.entries = {}

    def visit_ClassDef(self, node):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node):
        # У декорированных функций co_firstlineno указывает на первый декоратор.
        first = (node.decorator_list or [node])[0].lineno
        self.entries[str(self.path), first, node.name] = {
            "file": self.relative, "line": node.lineno,
            "name": ".".join([*self.scope, node.name]),
        }
        self.visit_ClassDef(node)

    visit_AsyncFunctionDef = visit_FunctionDef


class FunctionCoverage:
    def __init__(self, root: Path):
        self.uncovered = {}
        paths = [*root.glob("*.py"), *(root / "lafamily").rglob("*.py")]
        for path in sorted(paths, key=lambda p: p.relative_to(root).as_posix()):
            index = FunctionIndex(path, root)
            index.visit(ast.parse(path.read_bytes(), filename=str(path)))
            self.uncovered.update(index.entries)
        self.total = len(self.uncovered)

    def on_start(self, code, offset):
        self.uncovered.pop((code.co_filename, code.co_firstlineno, code.co_name), None)
        # Одного входа достаточно. Мониторинг действует и в потоке DatabaseWorker.
        return sys.monitoring.DISABLE

    def __enter__(self):
        monitor = sys.monitoring
        monitor.use_tool_id(monitor.COVERAGE_ID, "lafamily")
        monitor.register_callback(monitor.COVERAGE_ID, monitor.events.PY_START, self.on_start)
        monitor.set_events(monitor.COVERAGE_ID, monitor.events.PY_START)
        return self

    def __exit__(self, *exc):
        monitor = sys.monitoring
        monitor.set_events(monitor.COVERAGE_ID, 0)
        monitor.register_callback(monitor.COVERAGE_ID, monitor.events.PY_START, None)
        monitor.free_tool_id(monitor.COVERAGE_ID)

    def report(self):
        return {
            "total": self.total,
            "covered": self.total - len(self.uncovered),
            "uncovered": list(self.uncovered.values()),
        }
