"""Согласованная копия SQLite, включая ещё не перенесённые из WAL записи."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from lafamily.config import ROOT, database_path
from lafamily.storage.database_archives import verified_snapshot
from lafamily.errors import UserError


def create_backup(source: Path, directory: Path) -> Path:
    if not source.is_file():
        raise UserError("База ещё не создана. Сначала запустите бота.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"lafamily-{datetime.now(UTC):%Y-%m-%dT%H-%M-%S-%fZ}.sqlite"
    # Режим ro не создаёт пустую базу при ошибке в исходном пути.
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
        verified_snapshot(original, target)
    return target


if __name__ == "__main__":
    load_dotenv(ROOT / ".env")
    try:
        print(f"Резервная копия: {create_backup(database_path(), ROOT / 'backups')}")
    except UserError as error:
        raise SystemExit(str(error)) from error
    except (sqlite3.Error, OSError) as error:
        raise SystemExit(f"Не удалось сохранить проверенную копию ({type(error).__name__}).") from error
