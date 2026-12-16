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


@pytest.mark.parametrize(
    ("action", "message"),
    [("ABORT, 'marker rejected'", "marker rejected"), ("IGNORE", "missing migration marker")],
)
def test_marker_failure_also_rolls_back_migration(
    database: Path, action: str, message: str
) -> None:
    (database.parent / "002.sql").write_text(
        f"""
        -- Both statements and the migration marker must share a transaction.
        UPDATE items SET value = 'not; committed';
        CREATE TRIGGER reject_marker BEFORE INSERT ON schema_migrations
        WHEN NEW.version = '002.sql' BEGIN
            SELECT RAISE({action});
        END;
        """,
        encoding="utf-8",
    )
    with pytest.raises(sqlite3.IntegrityError, match=message):
        HubStore(database)
    with closing(sqlite3.connect(database)) as conn:
        assert conn.execute("SELECT * FROM items").fetchall() == [("original",)]
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [("001.sql",)]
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


def test_concurrent_first_open_uses_wal_and_applies_bundled_schema_once(tmp_path: Path) -> None:
    path = tmp_path / "hub.sqlite"
    ready = threading.Barrier(4, timeout=10)

    def open_store() -> dict[str, str]:
        ready.wait()
        with HubStore(path) as store:
            return store.schema_snapshot()

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(open_store) for _ in range(4)]
        snapshots = [future.result() for future in futures]
    assert all(snapshot == snapshots[0] for snapshot in snapshots)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        versions = conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        expected = sorted(p.name for p in db.MIGRATIONS_DIR.glob("*.sql"))
        assert [row[0] for row in versions] == expected


def test_wal_retries_transient_lock_but_stops_at_deadline(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hold a real rollback-journal lock until WAL initialization needs a retry.
    with closing(sqlite3.connect(database, autocommit=True)) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")
        with monkeypatch.context() as clock:
            clock.setattr(db, "_BUSY_TIMEOUT_MS", 0)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                HubStore(database)
        monkeypatch.setattr(db, "sleep", lambda _: blocker.execute("ROLLBACK"))
        with HubStore(database) as store:
            assert store.foreign_keys_enabled()
        assert blocker.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_wal_does_not_retry_read_only_error(
    database: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE existing (value TEXT)")
    readonly = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: readonly)
    monkeypatch.setattr(db, "sleep", lambda _: pytest.fail("unexpected retry"))
    with pytest.raises(sqlite3.OperationalError) as failure:
        HubStore(database)
    assert failure.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_READONLY


def test_failed_commit_rolls_back_before_reusing_store(tmp_path: Path) -> None:
    path = tmp_path / "hub.sqlite"
    with HubStore(path) as store:
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript("""
                CREATE TABLE dependent (
                    project TEXT REFERENCES projects(project_id) DEFERRABLE INITIALLY DEFERRED
                );
                CREATE TRIGGER defer_violation AFTER INSERT ON projects
                WHEN NEW.project_id = 'bad' BEGIN
                    INSERT INTO dependent VALUES ('missing');
                END;
            """)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            store.register_project(project_id="bad", name="Bad", canonical_root=str(tmp_path))
        assert store.get_project("bad") is None
        store.register_project(project_id="good", name="Good", canonical_root=str(tmp_path))
    with HubStore(path) as reopened:
        assert [p.project_id for p in reopened.list_projects()] == ["good"]
