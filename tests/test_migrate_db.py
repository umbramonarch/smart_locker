"""
File: test_migrate_db.py
Description: Migration tests for scripts/migrate_db.py — the locker_slot index
             is rebuilt from UNIQUE to non-unique inside one transaction:
             duplicate slot INSERTs then work, tag uniqueness still refuses,
             a failure mid-rebuild leaves the UNIQUE index intact, and a
             second run is a no-op. The users table is likewise rebuilt when
             uid_hmac / encrypted_card_uid still carry NOT NULL: cardless
             users then insert, non-NULL uid_hmac stays unique, rows and
             timestamps survive, a failure mid-rebuild leaves the legacy
             table intact, and a second run is a no-op.
Project: smart_locker/tests
Notes: Run with: python -m pytest tests/test_migrate_db.py -v
       Uses a temp SQLite file; monkeypatches migrate_db.DB_PATH.
"""
import sqlite3

import pytest


def _legacy_db(path):
    """Create the pre-shared-slots schema: unique slot index, two rows."""
    con = sqlite3.connect(path)
    con.execute("""
        CREATE TABLE devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pm_number VARCHAR(50) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            device_type VARCHAR(50) NOT NULL,
            locker_slot INTEGER,
            tag_hmac VARCHAR(64)
        )
    """)
    con.execute("CREATE UNIQUE INDEX ix_devices_tag_hmac ON devices (tag_hmac)")
    con.execute("CREATE UNIQUE INDEX ix_devices_locker_slot ON devices (locker_slot)")
    con.execute(
        "INSERT INTO devices (pm_number, name, device_type, locker_slot) "
        "VALUES ('PM-1', 'Scope', 'Tool', 3)"
    )
    con.execute(
        "INSERT INTO devices (pm_number, name, device_type, locker_slot) "
        "VALUES ('PM-2', 'Drill', 'Tool', 5)"
    )
    con.commit()
    con.close()


def _slot_index_flag(path):
    """(exists, unique) for ix_devices_locker_slot."""
    con = sqlite3.connect(path)
    rows = con.execute("PRAGMA index_list(devices)").fetchall()
    con.close()
    row = next((r for r in rows if r[1] == "ix_devices_locker_slot"), None)
    return (row is not None, bool(row[2]) if row else None)


def _index_names(path):
    con = sqlite3.connect(path)
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='index'"
    ).fetchall()
    con.close()
    return {r[0] for r in rows}


def _row_count(path):
    con = sqlite3.connect(path)
    n = con.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
    con.close()
    return n


def _devices_table(con):
    """Create the minimal devices schema migrate() expects to exist."""
    con.execute("""
        CREATE TABLE devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pm_number VARCHAR(50) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            device_type VARCHAR(50) NOT NULL,
            locker_slot INTEGER,
            tag_hmac VARCHAR(64)
        )
    """)
    con.execute("CREATE UNIQUE INDEX ix_devices_tag_hmac ON devices (tag_hmac)")


def _users_legacy_db(path):
    """Create the pre-cardless users schema: NOT NULL card columns, 2 rows."""
    con = sqlite3.connect(path)
    _devices_table(con)
    con.execute("""
        CREATE TABLE users (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            display_name VARCHAR(100) NOT NULL,
            role VARCHAR(5) NOT NULL,
            is_active BOOLEAN NOT NULL,
            uid_hmac VARCHAR(64) NOT NULL UNIQUE,
            encrypted_card_uid TEXT NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """)
    con.executemany(
        "INSERT INTO users (display_name, role, is_active, uid_hmac, "
        "encrypted_card_uid, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("Ada Lovelace", "admin", 1, "hmac-ada", "enc-ada",
             "2024-01-01 10:00:00", "2024-01-02 10:00:00"),
            ("Grace Hopper", "user", 1, "hmac-grace", "enc-grace",
             "2024-01-03 10:00:00", "2024-01-04 10:00:00"),
        ],
    )
    con.commit()
    con.close()


def _user_notnull(path, column):
    """notnull flag for a users column (None if the column is missing)."""
    con = sqlite3.connect(path)
    rows = con.execute("PRAGMA table_info(users)").fetchall()
    con.close()
    row = next((r for r in rows if r[1] == column), None)
    return bool(row[3]) if row else None


def _users_rows(path):
    """All users rows ordered by id, one full-row tuple each."""
    con = sqlite3.connect(path)
    rows = con.execute(
        "SELECT id, display_name, role, is_active, uid_hmac, encrypted_card_uid, "
        "created_at, updated_at FROM users ORDER BY id"
    ).fetchall()
    con.close()
    return rows


def _table_names(path):
    """Set of table names in the database."""
    con = sqlite3.connect(path)
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    con.close()
    return {r[0] for r in rows}


def test_locker_slot_index_rebuilt_nonunique(tmp_path, monkeypatch, capsys):
    """Old unique index -> non-unique; idempotent; rows/other indexes kept."""
    from scripts import migrate_db

    db = tmp_path / "old.db"
    _legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    assert _slot_index_flag(db) == (True, False)
    # tag_hmac keeps its unique index.
    assert "ix_devices_tag_hmac" in _index_names(db)

    con = sqlite3.connect(db)
    # Duplicate slots now insert freely; duplicate tag_hmac still refuses.
    con.execute(
        "INSERT INTO devices (pm_number, name, device_type, locker_slot) "
        "VALUES ('PM-3', 'Meter', 'Tool', 3)"
    )
    con.commit()
    rows = con.execute(
        "SELECT pm_number FROM devices WHERE locker_slot = 3 ORDER BY pm_number"
    ).fetchall()
    assert [r[0] for r in rows] == ["PM-1", "PM-3"]
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO devices (pm_number, name, device_type, tag_hmac) "
            "VALUES ('PM-4', 'Dupe', 'Tool', 'same-hmac')"
        )
        con.execute(
            "INSERT INTO devices (pm_number, name, device_type, tag_hmac) "
            "VALUES ('PM-5', 'Dupe2', 'Tool', 'same-hmac')"
        )
    con.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO devices (pm_number, name, device_type) "
            "VALUES ('PM-1', 'DupePm', 'Tool')"
        )
    con.rollback()
    con.close()

    # Second run is a no-op: still non-unique, all rows intact.
    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "SKIP  ix_devices_locker_slot (already non-unique)" in out
    assert _slot_index_flag(db) == (True, False)
    assert _row_count(db) == 3


def test_failed_rebuild_keeps_unique_index(tmp_path, monkeypatch):
    """If CREATE INDEX fails after DROP, the UNIQUE index must survive.

    The rebuild runs inside one explicit transaction; forcing the CREATE to
    raise must roll the DROP back — the legacy constraint is never lost
    without its replacement.
    """
    from scripts import migrate_db

    db = tmp_path / "old.db"
    _legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    real_connect = sqlite3.connect

    class FailingCursor:
        """Cursor wrapper that fails only the non-unique CREATE INDEX."""

        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, *a, **k):
            if sql.strip() == (
                "CREATE INDEX ix_devices_locker_slot ON devices (locker_slot)"
            ):
                raise sqlite3.OperationalError("injected disk failure")
            return self._cur.execute(sql, *a, **k)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class FlakyConnection(sqlite3.Connection):
        def cursor(self, *a, **k):
            return FailingCursor(super().cursor(*a, **k))

    def flaky_connect(*a, **k):
        k["factory"] = FlakyConnection
        return real_connect(*a, **k)

    monkeypatch.setattr(migrate_db.sqlite3, "connect", flaky_connect)

    with pytest.raises(sqlite3.OperationalError, match="injected disk failure"):
        migrate_db.migrate()

    # The UNIQUE index survived — the rebuild's transaction rolled back.
    assert _slot_index_flag(db) == (True, True)
    assert _row_count(db) == 2
    con = sqlite3.connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO devices (pm_number, name, device_type, locker_slot) "
            "VALUES ('PM-9', 'Blocked', 'Tool', 3)"
        )
    con.rollback()
    con.close()


def test_missing_index_is_created_nonunique(tmp_path, monkeypatch):
    """A DB with no slot index gets the non-unique one."""
    from scripts import migrate_db

    db = tmp_path / "bare.db"
    con = sqlite3.connect(db)
    con.execute("""
        CREATE TABLE devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pm_number VARCHAR(50) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            device_type VARCHAR(50) NOT NULL,
            locker_slot INTEGER
        )
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    assert _slot_index_flag(db) == (True, False)


def test_already_nonunique_index_is_untouched(tmp_path, monkeypatch, capsys):
    """A non-unique slot index skips the rebuild entirely."""
    from scripts import migrate_db

    db = tmp_path / "new.db"
    con = sqlite3.connect(db)
    con.execute("""
        CREATE TABLE devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pm_number VARCHAR(50) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            device_type VARCHAR(50) NOT NULL,
            locker_slot INTEGER
        )
    """)
    con.execute(
        "CREATE INDEX ix_devices_locker_slot ON devices (locker_slot)"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    assert "SKIP  ix_devices_locker_slot" in capsys.readouterr().out
    assert _slot_index_flag(db) == (True, False)


def test_status_borrower_composite_index_created_when_columns_exist(
    tmp_path, monkeypatch, capsys
):
    """A DB with status and current_borrower_id gets ix_devices_status_borrower."""
    from scripts import migrate_db

    db = tmp_path / "borrower_idx.db"
    con = sqlite3.connect(db)
    con.execute("""
        CREATE TABLE devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pm_number VARCHAR(50) NOT NULL UNIQUE,
            name VARCHAR(100) NOT NULL,
            device_type VARCHAR(50) NOT NULL,
            locker_slot INTEGER,
            status VARCHAR(20),
            current_borrower_id INTEGER
        )
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    capsys.readouterr()
    assert "ix_devices_status_borrower" in _index_names(db)

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "SKIP  ix_devices_status_borrower" in out
    assert "ix_devices_status_borrower" in _index_names(db)


def test_users_cardless_columns_rebuilt_nullable(tmp_path, monkeypatch, capsys):
    """Legacy NOT NULL card columns -> nullable; rows and uniqueness kept."""
    from scripts import migrate_db

    db = tmp_path / "users_old.db"
    _users_legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "REBUILD users (uid_hmac, encrypted_card_uid -> nullable)" in out

    # Both card columns lost their NOT NULL constraint.
    assert _user_notnull(db, "uid_hmac") is False
    assert _user_notnull(db, "encrypted_card_uid") is False

    # Every row survives with ids, roles, flags, and timestamps intact.
    assert _users_rows(db) == [
        (1, "Ada Lovelace", "admin", 1, "hmac-ada", "enc-ada",
         "2024-01-01 10:00:00", "2024-01-02 10:00:00"),
        (2, "Grace Hopper", "user", 1, "hmac-grace", "enc-grace",
         "2024-01-03 10:00:00", "2024-01-04 10:00:00"),
    ]

    # The unique index was recreated; no users_new table is left behind.
    assert "ix_users_uid_hmac" in _index_names(db)
    assert "users_new" not in _table_names(db)

    con = sqlite3.connect(db)
    # Multiple cardless users now insert freely (NULLs never collide).
    # Timestamps are still NOT NULL — the ORM always supplies them.
    con.execute(
        "INSERT INTO users (display_name, role, is_active, created_at, updated_at) "
        "VALUES ('Cardless One', 'user', 1, '2024-03-01 08:00:00', '2024-03-01 08:00:00')"
    )
    con.execute(
        "INSERT INTO users (display_name, role, is_active, created_at, updated_at) "
        "VALUES ('Cardless Two', 'user', 1, '2024-03-02 08:00:00', '2024-03-02 08:00:00')"
    )
    con.commit()
    cardless = con.execute(
        "SELECT COUNT(*) FROM users "
        "WHERE uid_hmac IS NULL AND encrypted_card_uid IS NULL"
    ).fetchone()[0]
    assert cardless == 2
    # Duplicate non-NULL uid_hmac still refuses (timestamps supplied so the
    # NOT NULL columns cannot mask the uniqueness failure).
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO users (display_name, role, is_active, uid_hmac, "
            "created_at, updated_at) VALUES ('Dupe Hmac', 'user', 1, 'hmac-ada', "
            "'2024-03-03 08:00:00', '2024-03-03 08:00:00')"
        )
    con.rollback()
    con.close()


def test_users_rebuild_second_run_skips(tmp_path, monkeypatch, capsys):
    """A second migrate() skips the users rebuild and keeps rows intact."""
    from scripts import migrate_db

    db = tmp_path / "users_old.db"
    _users_legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    capsys.readouterr()

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "SKIP  users cardless columns (already nullable)" in out
    assert _user_notnull(db, "uid_hmac") is False
    assert _user_notnull(db, "encrypted_card_uid") is False
    assert len(_users_rows(db)) == 2
    assert "ix_users_uid_hmac" in _index_names(db)


def test_failed_users_rebuild_keeps_legacy_table(tmp_path, monkeypatch):
    """If the rebuild fails after the DROP, the legacy table must survive.

    The rebuild runs inside one explicit transaction; forcing the CREATE
    UNIQUE INDEX to raise (after DROP TABLE + RENAME) must roll the whole
    swap back — NOT NULL constraints, rows, and the users table name are
    never lost, and users_new is not left behind.
    """
    from scripts import migrate_db

    db = tmp_path / "users_old.db"
    _users_legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    real_connect = sqlite3.connect

    class FailingCursor:
        """Cursor wrapper that fails only the users unique CREATE INDEX."""

        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, *a, **k):
            if sql.strip() == (
                "CREATE UNIQUE INDEX ix_users_uid_hmac ON users (uid_hmac)"
            ):
                raise sqlite3.OperationalError("injected disk failure")
            return self._cur.execute(sql, *a, **k)

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class FlakyConnection(sqlite3.Connection):
        def cursor(self, *a, **k):
            return FailingCursor(super().cursor(*a, **k))

    def flaky_connect(*a, **k):
        k["factory"] = FlakyConnection
        return real_connect(*a, **k)

    monkeypatch.setattr(migrate_db.sqlite3, "connect", flaky_connect)

    with pytest.raises(sqlite3.OperationalError, match="injected disk failure"):
        migrate_db.migrate()

    # The legacy NOT NULL users table survived — the rebuild rolled back.
    assert _user_notnull(db, "uid_hmac") is True
    assert _user_notnull(db, "encrypted_card_uid") is True
    assert _users_rows(db) == [
        (1, "Ada Lovelace", "admin", 1, "hmac-ada", "enc-ada",
         "2024-01-01 10:00:00", "2024-01-02 10:00:00"),
        (2, "Grace Hopper", "user", 1, "hmac-grace", "enc-grace",
         "2024-01-03 10:00:00", "2024-01-04 10:00:00"),
    ]
    assert "users_new" not in _table_names(db)
    con = sqlite3.connect(db)
    # Cardless INSERT is still refused: every column except the card pair
    # is supplied, so the failure comes from the surviving NOT NULL constraint.
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO users (display_name, role, is_active, created_at, "
            "updated_at) VALUES ('Blocked Cardless', 'user', 1, "
            "'2024-03-04 08:00:00', '2024-03-04 08:00:00')"
        )
    con.rollback()
    con.close()


def test_nullable_users_missing_index_is_created(tmp_path, monkeypatch, capsys):
    """Already-nullable card columns skip the rebuild; missing index created."""
    from scripts import migrate_db

    db = tmp_path / "users_new.db"
    con = sqlite3.connect(db)
    _devices_table(con)
    con.execute("""
        CREATE TABLE users (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            display_name VARCHAR(100) NOT NULL,
            role VARCHAR(5) NOT NULL,
            is_active BOOLEAN NOT NULL,
            uid_hmac VARCHAR(64),
            encrypted_card_uid TEXT,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """)
    con.execute(
        "INSERT INTO users (display_name, role, is_active, created_at, "
        "updated_at) VALUES ('Already Nullable', 'user', 1, "
        "'2024-02-01 09:00:00', '2024-02-01 09:00:00')"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "SKIP  users cardless columns (already nullable)" in out
    assert "REBUILD users" not in out
    assert _user_notnull(db, "uid_hmac") is False
    assert _user_notnull(db, "encrypted_card_uid") is False

    # ix_users_uid_hmac was ensured and is UNIQUE.
    con = sqlite3.connect(db)
    rows = con.execute("PRAGMA index_list(users)").fetchall()
    con.close()
    row = next((r for r in rows if r[1] == "ix_users_uid_hmac"), None)
    assert row is not None and row[2] == 1
    assert len(_users_rows(db)) == 1

