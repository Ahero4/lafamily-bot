"""Проверка исходников без импорта бота, подключения к Discord и открытия БД."""
import ast
from pathlib import Path

root=Path(__file__).resolve().parents[1]
files = list(root.glob('*.py'))
for folder in ('lafamily', 'tests', 'tools'):
    files.extend((root / folder).rglob('*.py'))
for path in files:ast.parse(path.read_text(encoding='utf-8-sig'),filename=str(path))
print(f'Синтаксис: {len(files)} файлов OK')
