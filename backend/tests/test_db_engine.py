from pathlib import Path

from sqlalchemy import text

from app.db.session import create_db_engine, ensure_sqlite_directory


def test_file_database_uses_wal_and_foreign_keys(tmp_path: Path) -> None:
    url = f"sqlite:///{(tmp_path / 'nested' / 'dir' / 'fgr.db').as_posix()}"
    ensure_sqlite_directory(url)
    engine = create_db_engine(url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert connection.execute(text("PRAGMA foreign_keys")).scalar() == 1
    finally:
        engine.dispose()
    assert (tmp_path / "nested" / "dir").is_dir()


def test_in_memory_database_still_works() -> None:
    engine = create_db_engine("sqlite://")
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT 1")).scalar() == 1
    finally:
        engine.dispose()
