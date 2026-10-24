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
             table intact, and a second run is a no-op. The transaction_logs
             table is rebuilt when user_id still carries NOT NULL: user_id
             becomes nullable with ON DELETE SET NULL, user_name_snapshot is
             backfilled from users.display_name, ix_transaction_logs_timestamp
             is created, a failure mid-rebuild leaves the legacy table intact
             with foreign_keys restored, and a second run is a no-op. A Plan-07
             database (user_id already nullable, device_id still NOT NULL) is
             likewise rebuilt: device_id becomes nullable with ON DELETE SET
             NULL, device_pm_snapshot and device_name_snapshot are backfilled
             from devices and survive a FK-ON devices delete, and the Excel
             export falls back to device_name_snapshot for detached rows.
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


def _transaction_logs_legacy_db(path):
    """Create a legacy transaction_logs schema with NOT NULL user_id and 2 rows."""
    con = sqlite3.connect(path)
    _devices_table(con)
    con.execute(
        "INSERT INTO devices (pm_number, name, device_type, locker_slot) "
        "VALUES ('PM-10', 'Oscilloscope', 'Instrument', 1)"
    )
    con.execute("""
        CREATE TABLE users (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            display_name VARCHAR(100) NOT NULL,
            role VARCHAR(5) NOT NULL,
            is_active BOOLEAN NOT NULL,
            uid_hmac VARCHAR(64) UNIQUE,
            encrypted_card_uid TEXT,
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
    con.execute("""
        CREATE TABLE transaction_logs (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            device_id INTEGER NOT NULL REFERENCES devices(id),
            transaction_type VARCHAR(6) NOT NULL,
            timestamp DATETIME NOT NULL,
            notes TEXT,
            performed_by_id INTEGER REFERENCES users(id)
        )
    """)
    con.executemany(
        "INSERT INTO transaction_logs (user_id, device_id, transaction_type, "
        "timestamp, notes, performed_by_id) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (2, 1, "borrow", "2024-02-01 12:00:00", "Borrowed for lab", None),
            (2, 1, "return", "2024-02-02 15:30:00", "Admin return", 1),
        ],
    )
    con.commit()
    con.close()


def _txn_notnull(path, column):
    """notnull flag for a transaction_logs column (None if missing)."""
    con = sqlite3.connect(path)
    rows = con.execute("PRAGMA table_info(transaction_logs)").fetchall()
    con.close()
    row = next((r for r in rows if r[1] == column), None)
    return bool(row[3]) if row else None


def _txn_rows(path):
    """All transaction_logs rows ordered by id."""
    con = sqlite3.connect(path)
    rows = con.execute(
        "SELECT id, user_id, device_id, transaction_type, timestamp, "
        "notes, performed_by_id, user_name_snapshot "
        "FROM transaction_logs ORDER BY id"
    ).fetchall()
    con.close()
    return rows


def test_transaction_logs_rebuilt_nullable_with_snapshot_backfill(
    tmp_path, monkeypatch, capsys
):
    """Legacy transaction_logs -> nullable user_id, backfilled snapshot, index."""
    from scripts import migrate_db

    db = tmp_path / "txn_old.db"
    _transaction_logs_legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert (
        "REBUILD transaction_logs (user_id -> nullable, +user_name_snapshot)"
        in out
    )

    assert _txn_notnull(db, "user_id") is False
    assert _txn_notnull(db, "user_name_snapshot") is False
    assert "ix_transaction_logs_timestamp" in _index_names(db)
    assert "transaction_logs_new" not in _table_names(db)

    assert _txn_rows(db) == [
        (
            1, 2, 1, "borrow", "2024-02-01 12:00:00",
            "Borrowed for lab", None, "Grace Hopper",
        ),
        (
            2, 2, 1, "return", "2024-02-02 15:30:00",
            "Admin return", 1, "Grace Hopper",
        ),
    ]

    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys = ON")
    # Inserting a row with NULL user_id and a snapshot succeeds.
    con.execute(
        "INSERT INTO transaction_logs (user_id, device_id, transaction_type, "
        "timestamp, notes, performed_by_id, user_name_snapshot) "
        "VALUES (NULL, 1, 'borrow', '2024-02-03 09:00:00', NULL, NULL, 'Ghost User')"
    )
    # Deleting user 2 cascades ON DELETE SET NULL on user_id while keeping snapshot.
    con.execute("DELETE FROM users WHERE id = 2")
    con.commit()
    rows = con.execute(
        "SELECT id, user_id, user_name_snapshot FROM transaction_logs ORDER BY id"
    ).fetchall()
    con.close()
    assert rows == [
        (1, None, "Grace Hopper"),
        (2, None, "Grace Hopper"),
        (3, None, "Ghost User"),
    ]


def test_transaction_logs_rebuild_second_run_skips(
    tmp_path, monkeypatch, capsys
):
    """Second migrate() run skips transaction_logs rebuild, column, and index."""
    from scripts import migrate_db

    db = tmp_path / "txn_old.db"
    _transaction_logs_legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    capsys.readouterr()

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "SKIP  transaction_logs.user_id (already nullable)" in out
    assert "SKIP  transaction_logs.user_name_snapshot (already exists)" in out
    assert "SKIP  ix_transaction_logs_timestamp (already exists)" in out
    assert len(_txn_rows(db)) == 2


def test_failed_transaction_logs_rebuild_keeps_legacy_table(
    tmp_path, monkeypatch
):
    """Mid-rebuild failure rolls back transaction_logs and restores foreign_keys."""
    from scripts import migrate_db

    db = tmp_path / "txn_old.db"
    _transaction_logs_legacy_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    real_connect = sqlite3.connect
    fk_states_in_finally = []

    class FailingCursor:
        """Cursor wrapper that fails on ix_transaction_logs_timestamp creation."""

        def __init__(self, cur):
            self._cur = cur

        def execute(self, sql, *a, **k):
            normalized = " ".join(sql.split())
            if normalized == (
                "CREATE INDEX ix_transaction_logs_timestamp "
                "ON transaction_logs (timestamp)"
            ):
                raise sqlite3.OperationalError("injected txn index failure")
            res = self._cur.execute(sql, *a, **k)
            if normalized == "PRAGMA foreign_keys = ON":
                fk_val = self._cur.execute("PRAGMA foreign_keys").fetchone()[0]
                fk_states_in_finally.append(fk_val)
            return res

        def __getattr__(self, name):
            return getattr(self._cur, name)

    class FlakyConnection(sqlite3.Connection):
        def cursor(self, *a, **k):
            return FailingCursor(super().cursor(*a, **k))

    def flaky_connect(*a, **k):
        k["factory"] = FlakyConnection
        return real_connect(*a, **k)

    monkeypatch.setattr(migrate_db.sqlite3, "connect", flaky_connect)

    with pytest.raises(
        sqlite3.OperationalError, match="injected txn index failure"
    ):
        migrate_db.migrate()

    # PRAGMA foreign_keys = ON ran in the finally block and restored FK state to 1.
    assert fk_states_in_finally == [1]

    # Legacy NOT NULL table and its rows survived intact.
    assert _txn_notnull(db, "user_id") is True
    assert _txn_notnull(db, "user_name_snapshot") is None
    assert "transaction_logs_new" not in _table_names(db)
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT id, user_id, device_id, transaction_type, timestamp, "
        "notes, performed_by_id FROM transaction_logs ORDER BY id"
    ).fetchall()
    assert rows == [
        (1, 2, 1, "borrow", "2024-02-01 12:00:00", "Borrowed for lab", None),
        (2, 2, 1, "return", "2024-02-02 15:30:00", "Admin return", 1),
    ]
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO transaction_logs (user_id, device_id, transaction_type, "
            "timestamp) VALUES (NULL, 1, 'borrow', '2024-02-04 10:00:00')"
        )
    con.rollback()
    con.close()


def test_nullable_transaction_logs_adds_missing_snapshot_and_index(
    tmp_path, monkeypatch, capsys
):
    """Already-nullable user_id skips rebuild but adds snapshot and index."""
    from scripts import migrate_db

    db = tmp_path / "txn_nullable.db"
    con = sqlite3.connect(db)
    _devices_table(con)
    con.execute(
        "INSERT INTO devices (pm_number, name, device_type, locker_slot) "
        "VALUES ('PM-20', 'Multimeter', 'Instrument', 2)"
    )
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
        "updated_at) VALUES ('Alan Turing', 'user', 1, "
        "'2024-01-01 10:00:00', '2024-01-01 10:00:00')"
    )
    con.execute("""
        CREATE TABLE transaction_logs (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            device_id INTEGER NOT NULL REFERENCES devices(id),
            transaction_type VARCHAR(6) NOT NULL,
            timestamp DATETIME NOT NULL,
            notes TEXT,
            performed_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL
        )
    """)
    con.execute(
        "INSERT INTO transaction_logs (user_id, device_id, transaction_type, "
        "timestamp) VALUES (1, 1, 'borrow', '2024-03-01 10:00:00')"
    )
    con.commit()
    con.close()
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "SKIP  transaction_logs.user_id (already nullable)" in out
    assert "ADD   transaction_logs.user_name_snapshot VARCHAR(100)" in out
    assert "CREATE INDEX ix_transaction_logs_timestamp" in out
    assert _txn_rows(db) == [
        (1, 1, 1, "borrow", "2024-03-01 10:00:00", None, None, "Alan Turing"),
    ]


def _transaction_logs_plan07_db(path):
    """Plan-07 schema: user_id already nullable + user_name_snapshot,
    but device_id still NOT NULL and no device snapshot columns."""
    con = sqlite3.connect(path)
    _devices_table(con)
    con.execute(
        "INSERT INTO devices (pm_number, name, device_type, locker_slot) "
        "VALUES ('PM-10', 'Oscilloscope', 'Instrument', 1)"
    )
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
        "updated_at) VALUES ('Grace Hopper', 'user', 1, "
        "'2024-01-03 10:00:00', '2024-01-04 10:00:00')"
    )
    con.execute("""
        CREATE TABLE transaction_logs (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            device_id INTEGER NOT NULL REFERENCES devices(id),
            transaction_type VARCHAR(6) NOT NULL,
            timestamp DATETIME NOT NULL,
            notes TEXT,
            performed_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            user_name_snapshot VARCHAR(100)
        )
    """)
    con.execute(
        "CREATE INDEX ix_transaction_logs_timestamp ON transaction_logs (timestamp)"
    )
    con.execute(
        "INSERT INTO transaction_logs (user_id, device_id, transaction_type, "
        "timestamp, notes, performed_by_id, user_name_snapshot) "
        "VALUES (1, 1, 'borrow', '2024-04-01 09:00:00', 'Lab borrow', NULL, "
        "'Grace Hopper')"
    )
    con.commit()
    con.close()


def test_plan07_transaction_logs_device_id_rebuilt_nullable_with_snapshots(
    tmp_path, monkeypatch, capsys
):
    """Plan-07 db (nullable user_id, NOT NULL device_id) rebuilds device_id.

    The rebuild is triggered by device_id alone, keeps the existing
    user_name_snapshot values, backfills device_pm_snapshot and
    device_name_snapshot from devices, and re-creates the timestamp index.
    """
    from scripts import migrate_db

    db = tmp_path / "txn_plan07.db"
    _transaction_logs_plan07_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))

    migrate_db.migrate()
    out = capsys.readouterr().out
    assert "SKIP  transaction_logs.user_id (already nullable)" in out
    assert (
        "REBUILD transaction_logs (user_id -> nullable, +user_name_snapshot) "
        "(device_id -> nullable, +device_pm_snapshot, +device_name_snapshot)"
        in out
    )

    assert _txn_notnull(db, "user_id") is False
    assert _txn_notnull(db, "device_id") is False
    assert "transaction_logs_new" not in _table_names(db)

    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT id, user_id, device_id, user_name_snapshot, "
        "device_pm_snapshot, device_name_snapshot "
        "FROM transaction_logs ORDER BY id"
    ).fetchall()
    con.close()
    assert rows == [
        (1, 1, 1, "Grace Hopper", "PM-10", "Oscilloscope"),
    ]


def test_deleting_device_with_fk_on_sets_device_id_null_preserving_snapshots(
    tmp_path, monkeypatch
):
    """With PRAGMA foreign_keys = ON, deleting a devices row NULLs device_id
    while the backfilled device_pm_snapshot and device_name_snapshot survive."""
    from scripts import migrate_db

    db = tmp_path / "txn_plan07_fk.db"
    _transaction_logs_plan07_db(db)
    monkeypatch.setattr(migrate_db, "DB_PATH", str(db))
    migrate_db.migrate()

    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys = ON")
    # Inserting a row with NULL device_id plus snapshots succeeds.
    con.execute(
        "INSERT INTO transaction_logs (user_id, device_id, transaction_type, "
        "timestamp, notes, performed_by_id, user_name_snapshot, "
        "device_pm_snapshot, device_name_snapshot) "
        "VALUES (1, NULL, 'return', '2024-04-02 10:00:00', NULL, NULL, "
        "'Grace Hopper', 'PM-10', 'Oscilloscope')"
    )
    # Deleting the devices row sets device_id to NULL via ON DELETE SET NULL
    # while keeping both device snapshots.
    con.execute("DELETE FROM devices WHERE id = 1")
    con.commit()
    rows = con.execute(
        "SELECT id, device_id, device_pm_snapshot, device_name_snapshot "
        "FROM transaction_logs ORDER BY id"
    ).fetchall()
    con.close()
    assert rows == [
        (1, None, "PM-10", "Oscilloscope"),
        (2, None, "PM-10", "Oscilloscope"),
    ]


def test_excel_export_uses_device_name_snapshot_when_device_deleted(tmp_path):
    """Excel export falls back to device_name_snapshot when device_id is NULL."""
    from datetime import datetime, timezone

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from smart_locker.database.models import (
        Base,
        TransactionLog,
        TransactionType,
        User,
        UserRole,
    )
    from smart_locker.sync.excel_sync import _build_workbook

    db_file = tmp_path / "excel_device_snapshot.db"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(display_name="Lab User", role=UserRole.USER, is_active=True)
        session.add(user)
        session.flush()
        session.add(
            TransactionLog(
                user_id=user.id,
                device_id=None,
                device_pm_snapshot="PM-77",
                device_name_snapshot="Retired Analyzer",
                transaction_type=TransactionType.BORROW,
                timestamp=datetime(2025, 2, 20, 14, 30, 0, tzinfo=timezone.utc),
                notes="Historical borrow of a deleted unit",
            )
        )
        session.commit()

    wb = _build_workbook(engine)
    ws_txn = wb["Transactions"]
    rows = list(ws_txn.iter_rows(values_only=True))
    engine.dispose()

    assert rows[0] == ("Date", "User", "Device", "Type", "Performed By", "Notes")
    assert rows[1] == (
        "2025-02-20 14:30:00",
        "Lab User",
        "Retired Analyzer",
        "borrow",
        "",
        "Historical borrow of a deleted unit",
    )


def test_excel_export_uses_user_name_snapshot_when_user_deleted(tmp_path):
    """Excel export falls back to user_name_snapshot when user_id is NULL."""
    from datetime import datetime, timezone

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from smart_locker.database.models import (
        Base,
        Device,
        TransactionLog,
        TransactionType,
        User,
        UserRole,
    )
    from smart_locker.sync.excel_sync import _build_workbook

    db_file = tmp_path / "excel_snapshot.db"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)

    with Session(engine) as session:
        admin = User(display_name="Admin User", role=UserRole.ADMIN, is_active=True)
        dev = Device(
            pm_number="PM-99",
            name="Signal Generator",
            device_type="Instrument",
            locker_slot=4,
        )
        session.add_all([admin, dev])
        session.flush()
        session.add(
            TransactionLog(
                user_id=None,
                user_name_snapshot="Deleted Colleague",
                device_id=dev.id,
                transaction_type=TransactionType.BORROW,
                timestamp=datetime(2025, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
                notes="Historical borrow",
                performed_by_id=admin.id,
            )
        )
        session.commit()

    wb = _build_workbook(engine)
    ws_txn = wb["Transactions"]
    rows = list(ws_txn.iter_rows(values_only=True))
    engine.dispose()

    assert rows[0] == ("Date", "User", "Device", "Type", "Performed By", "Notes")
    assert rows[1] == (
        "2025-01-15 10:00:00",
        "Deleted Colleague",
        "Signal Generator",
        "borrow",
        "Admin User",
        "Historical borrow",
    )



