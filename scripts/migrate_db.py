"""
File: migrate_db.py
Description: Database migration script. Adds columns and tables introduced after
             the initial schema. Handles column additions (locker_slot,
             description, image_path, pm_number, manufacturer, model, barcode,
             calibration_due, tag_hmac), table creation (registrants for
             self-service registration name list), and the users table rebuild
             that makes uid_hmac / encrypted_card_uid nullable to support
             cardless ("pending card") users. Safe to run multiple times
             — skips columns, indexes, tables, and already-nullable columns.
Project: smart_locker/scripts
Notes: Usage: python -m scripts.migrate_db
       Uses raw SQLite PRAGMA introspection, not SQLAlchemy Alembic.
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import DB_PATH


def _column_exists(cursor: sqlite3.Cursor, table: str, column: str) -> bool:
    """Check whether a column already exists in a SQLite table.

    Uses ``PRAGMA table_info`` to inspect the table schema and avoids
    duplicate ALTER TABLE errors during migration.

    Args:
        cursor: An open SQLite cursor.
        table: Name of the table to inspect.
        column: Column name to look for.

    Returns:
        True if the column exists, False otherwise.
    """
    cursor.execute(f"PRAGMA table_info({table})")
    return any(row[1] == column for row in cursor.fetchall())


def _column_is_not_null(cursor: sqlite3.Cursor, table: str, column: str) -> bool:
    """Return True when ``table.column`` currently has a NOT NULL constraint.

    Args:
        cursor: An open SQLite cursor.
        table: Table name to inspect.
        column: Column name to inspect.

    Returns:
        True if the column exists and its ``notnull`` flag is non-zero.
    """
    cursor.execute(f"PRAGMA table_info({table})")
    # Rows: (cid, name, type, notnull, dflt_value, pk)
    return any(row[1] == column and bool(row[3]) for row in cursor.fetchall())


def _table_exists(cursor: sqlite3.Cursor, table_name: str) -> bool:
    """Check whether a table already exists in the SQLite database.

    Queries the ``sqlite_master`` system table for a matching table name.

    Args:
        cursor: An open SQLite cursor.
        table_name: Name of the table to look for.

    Returns:
        True if the table exists, False otherwise.
    """
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    return cursor.fetchone() is not None


def _index_exists(cursor: sqlite3.Cursor, index_name: str) -> bool:
    """Check whether a named index already exists.

    Args:
        cursor: An open SQLite cursor.
        index_name: Name of the index to look for.

    Returns:
        True if the index exists, False otherwise.
    """
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
        (index_name,),
    )
    return cursor.fetchone() is not None


def _index_is_unique(cursor: sqlite3.Cursor, table: str, index_name: str) -> bool:
    """Whether a named index on a table is UNIQUE.

    Uses ``PRAGMA index_list`` — the ``unique`` flag column — so a unique
    index under the same name is detected and rebuilt, while an already
    non-unique index is left alone.

    Args:
        cursor: An open SQLite cursor.
        table: Table that owns the index.
        index_name: Name of the index to inspect.

    Returns:
        True if the index exists and is unique, False otherwise.
    """
    cursor.execute(f"PRAGMA index_list({table})")
    # Rows: (seq, name, unique, origin, partial)
    return any(row[1] == index_name and row[2] for row in cursor.fetchall())


def migrate() -> None:
    """Apply pending schema migrations to the Smart Locker database.

    Iterates over a list of (table, column, type) tuples and adds each
    column via ALTER TABLE if it does not already exist, creates missing
    tables and indexes, and rebuilds the ``users`` table when its card
    columns still carry a NOT NULL constraint (cardless-user support).
    Safe to run multiple times — existing/already-migrated objects are
    skipped.

    Returns:
        None. Progress is printed to stdout.
    """
    print(f"Migrating database: {DB_PATH}")
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()

    # Each tuple is (table_name, column_name, SQLite_column_type)
    migrations = [
        ("devices", "locker_slot", "INTEGER"),
        ("devices", "description", "TEXT"),
        ("devices", "image_path", "VARCHAR(255)"),
        ("devices", "pm_number", "VARCHAR(50)"),
        ("devices", "manufacturer", "VARCHAR(100)"),
        ("devices", "model", "VARCHAR(100)"),
        ("devices", "barcode", "VARCHAR(100)"),
        ("devices", "calibration_due", "DATE"),
        ("devices", "tag_hmac", "VARCHAR(64)"),
    ]

    for table, column, col_type in migrations:
        if _column_exists(cur, table, column):
            print(f"  SKIP  {table}.{column} (already exists)")
        else:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
            print(f"  ADD   {table}.{column} {col_type}")

    # Unique index: many unbound devices may share NULL tag_hmac.
    if _index_exists(cur, "ix_devices_tag_hmac"):
        print("  SKIP  ix_devices_tag_hmac (already exists)")
    else:
        cur.execute(
            "CREATE UNIQUE INDEX ix_devices_tag_hmac ON devices (tag_hmac)"
        )
        print("  CREATE UNIQUE INDEX ix_devices_tag_hmac")

    # Locker slots are shared: several devices may sit in one slot, so the
    # index is non-unique. A legacy UNIQUE index of the same name is dropped
    # and recreated non-unique inside one explicit transaction — a failure
    # mid-rebuild must roll back so the UNIQUE index is never lost without
    # its replacement (SQLite cannot alter an index in place). An already
    # non-unique index is skipped.
    try:
        cur.execute("BEGIN IMMEDIATE")
        if _index_is_unique(cur, "devices", "ix_devices_locker_slot"):
            cur.execute("DROP INDEX ix_devices_locker_slot")
            cur.execute(
                "CREATE INDEX ix_devices_locker_slot ON devices (locker_slot)"
            )
            print("  REBUILD ix_devices_locker_slot (unique -> non-unique)")
        elif _index_exists(cur, "ix_devices_locker_slot"):
            print("  SKIP  ix_devices_locker_slot (already non-unique)")
        else:
            cur.execute(
                "CREATE INDEX ix_devices_locker_slot ON devices (locker_slot)"
            )
            print("  CREATE INDEX ix_devices_locker_slot")
        con.commit()
    except Exception:
        con.rollback()
        raise

    # Composite index for per-user borrow count and borrowed-device lookups.
    if _column_exists(cur, "devices", "status") and _column_exists(
        cur, "devices", "current_borrower_id"
    ):
        if _index_exists(cur, "ix_devices_status_borrower"):
            print("  SKIP  ix_devices_status_borrower (already exists)")
        else:
            cur.execute(
                "CREATE INDEX ix_devices_status_borrower ON devices (status, current_borrower_id)"
            )
            print("  CREATE INDEX ix_devices_status_borrower")

    # --- Table creation: registrants (self-service registration name list) ---
    if _table_exists(cur, "registrants"):
        print("  SKIP  registrants table (already exists)")
    else:
        cur.execute("""
            CREATE TABLE registrants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                display_name VARCHAR(100) NOT NULL UNIQUE,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        print("  CREATE registrants table")

    # --- Table rebuild: users (cardless "pending card" support) ---
    # Legacy schemas enforce NOT NULL on uid_hmac / encrypted_card_uid, which
    # blocks cardless users (an admin assigns a device to a colleague before
    # the colleague has tapped their NFC card). SQLite cannot drop a NOT NULL
    # constraint in place, so the table is rebuilt inside one explicit
    # transaction — a failure mid-rebuild must roll back so the old table is
    # never lost. Foreign keys are disabled for the rebuild so DROP TABLE does
    # not check rows in devices / transaction_logs that reference users.
    if _table_exists(cur, "users"):
        if _column_is_not_null(cur, "users", "uid_hmac") or _column_is_not_null(
            cur, "users", "encrypted_card_uid"
        ):
            cur.execute("PRAGMA foreign_keys = OFF")
            try:
                cur.execute("BEGIN IMMEDIATE")
                cur.execute("""
                    CREATE TABLE users_new (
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
                cur.execute("""
                    INSERT INTO users_new (
                        id, display_name, role, is_active,
                        uid_hmac, encrypted_card_uid, created_at, updated_at
                    )
                    SELECT
                        id, display_name, role, is_active,
                        uid_hmac, encrypted_card_uid, created_at, updated_at
                    FROM users
                """)
                cur.execute("DROP TABLE users")
                cur.execute("ALTER TABLE users_new RENAME TO users")
                cur.execute(
                    "CREATE UNIQUE INDEX ix_users_uid_hmac ON users (uid_hmac)"
                )
                con.commit()
                print("  REBUILD users (uid_hmac, encrypted_card_uid -> nullable)")
            except Exception:
                con.rollback()
                raise
            finally:
                cur.execute("PRAGMA foreign_keys = ON")
        else:
            print("  SKIP  users cardless columns (already nullable)")
            if not _index_exists(cur, "ix_users_uid_hmac"):
                cur.execute(
                    "CREATE UNIQUE INDEX ix_users_uid_hmac ON users (uid_hmac)"
                )
                print("  CREATE UNIQUE INDEX ix_users_uid_hmac")

    con.commit()
    con.close()
    print("Migration complete.")


if __name__ == "__main__":
    migrate()
