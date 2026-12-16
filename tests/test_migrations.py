"""Regression tests for the store's migration transaction boundaries."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from hub import db
from hub.db import HubStore


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(db, "MIGRATIONS_DIR", tmp_path)
    (tmp_path / "001.sql").write_text(
        "CREATE TABLE items (value TEXT); INSERT INTO items VALUES ('original');",
        encoding="utf-8",
    )
    return tmp_path / "test.sqlite"


def test_failed_upgrade_rolls_back_schema_and_data_then_retries(database: Path) -> None:
    upgrade = database.parent / "002.sql"
    sql = """
        ALTER TABLE items ADD COLUMN revision INTEGER DEFAULT 0;
        UPDATE items SET value = 'upgraded', revision = 1;
    """
    upgrade.write_text(sql + "INSERT INTO missing VALUES (1);", encoding="utf-8")
    with pytest.raises(sqlite3.OperationalError, match="no such table: missing"):
        HubStore(database)

    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT * FROM items").fetchall() == [("original",)]
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [("001.sql",)]

    upgrade.write_text(sql, encoding="utf-8")
    with HubStore(database) as store:
        expected = store.schema_snapshot()
    with HubStore(database) as reopened:
        assert reopened.schema_snapshot() == expected
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT * FROM items").fetchall() == [("upgraded", 1)]
        versions = conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        assert versions.fetchall() == [("001.sql",), ("002.sql",)]


def test_marker_failure_also_rolls_back_migration(database: Path) -> None:
    (database.parent / "002.sql").write_text(
        """
        -- Both statements and the migration marker must share a transaction.
        UPDATE items SET value = 'not; committed';
        CREATE TRIGGER reject_marker BEFORE INSERT ON schema_migrations
        WHEN NEW.version = '002.sql' BEGIN
            SELECT RAISE(ABORT, 'marker rejected');
        END;
        """,
        encoding="utf-8",
    )
    with pytest.raises(sqlite3.IntegrityError, match="marker rejected"):
        HubStore(database)
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT * FROM items").fetchall() == [("original",)]
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='reject_marker'").fetchone()


def test_concurrent_reopens_apply_upgrade_once(database: Path) -> None:
    with HubStore(database):
        pass
    (database.parent / "002.sql").write_text(
        "ALTER TABLE items ADD COLUMN revision INTEGER DEFAULT 0; "
        "UPDATE items SET revision = revision + 1;",
        encoding="utf-8",
    )
    ready = threading.Barrier(2, timeout=10)

    def reopen() -> None:
        ready.wait()
        with HubStore(database):
            pass

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(reopen) for _ in range(2)]
        for future in futures:
            future.result()
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT revision FROM items").fetchall() == [(1,)]
