from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS providers (
                npi TEXT PRIMARY KEY,
                entity_type_code TEXT NOT NULL,
                organization_name TEXT NOT NULL,
                enumeration_date TEXT,
                practice_address1 TEXT,
                practice_address2 TEXT,
                practice_city TEXT,
                practice_state TEXT,
                practice_postal_code TEXT,
                mailing_address1 TEXT,
                mailing_address2 TEXT,
                mailing_city TEXT,
                mailing_state TEXT,
                mailing_postal_code TEXT,
                mailing_phone TEXT,
                practice_phone TEXT,
                authorized_official_phone TEXT,
                authorized_official_first_name TEXT,
                authorized_official_last_name TEXT,
                taxonomy_code_primary TEXT,
                taxonomy_group_primary TEXT,
                taxonomy_common_name TEXT,
                last_update_date TEXT,
                source_file TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_providers_org_name ON providers(organization_name);
            CREATE INDEX IF NOT EXISTS idx_providers_state ON providers(practice_state, mailing_state);
            CREATE INDEX IF NOT EXISTS idx_providers_enum_date ON providers(enumeration_date);
            CREATE INDEX IF NOT EXISTS idx_providers_taxonomy_code ON providers(taxonomy_code_primary);

            CREATE TABLE IF NOT EXISTS provider_crm (
                npi TEXT PRIMARY KEY REFERENCES providers(npi) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'new',
                notes TEXT NOT NULL DEFAULT '',
                last_touched_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_provider_crm_status ON provider_crm(status);

            CREATE TABLE IF NOT EXISTS provider_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                npi TEXT NOT NULL REFERENCES providers(npi) ON DELETE CASCADE,
                action_date TEXT NOT NULL,
                action_type TEXT NOT NULL,
                details TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_provider_actions_npi_date
                ON provider_actions(npi, action_date DESC);

            CREATE TABLE IF NOT EXISTS source_imports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_key TEXT NOT NULL UNIQUE,
                source_url TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT,
                imported_at TEXT NOT NULL DEFAULT (datetime('now')),
                row_count INTEGER NOT NULL DEFAULT 0,
                entity2_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                notes TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_source_imports_end_date ON source_imports(end_date DESC);

            CREATE TABLE IF NOT EXISTS taxonomy_map (
                code TEXT PRIMARY KEY,
                common_name TEXT NOT NULL,
                description TEXT,
                source TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS ui_filter_states (
                id TEXT PRIMARY KEY,
                state_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            """
        )
        _ensure_provider_columns(
            conn,
            [
                ("authorized_official_first_name", "TEXT"),
                ("authorized_official_last_name", "TEXT"),
            ],
        )
        _ensure_taxonomy_columns(conn, [("description", "TEXT")])


def ensure_crm_rows(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        INSERT INTO provider_crm (npi)
        SELECT p.npi
        FROM providers p
        WHERE NOT EXISTS (
            SELECT 1 FROM provider_crm c WHERE c.npi = p.npi
        );
        """
    )


def _ensure_provider_columns(
    conn: sqlite3.Connection, required: list[tuple[str, str]]
) -> None:
    rows = conn.execute("PRAGMA table_info(providers);").fetchall()
    existing = {row["name"] for row in rows}
    for col_name, col_type in required:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE providers ADD COLUMN {col_name} {col_type};")


def taxonomy_lookup(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT code, common_name FROM taxonomy_map").fetchall()
    return {row["code"]: row["common_name"] for row in rows}


def upsert_taxonomy_rows(
    conn: sqlite3.Connection, rows: Iterable[tuple[str, str, str, str]]
) -> int:
    to_insert = [
        (code, name, description, source)
        for code, name, description, source in rows
        if code and name
    ]
    if not to_insert:
        return 0
    conn.executemany(
        """
        INSERT INTO taxonomy_map(code, common_name, description, source, updated_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT(code) DO UPDATE SET
            common_name = excluded.common_name,
            description = excluded.description,
            source = excluded.source,
            updated_at = excluded.updated_at;
        """,
        to_insert,
    )
    return len(to_insert)


def _ensure_taxonomy_columns(
    conn: sqlite3.Connection, required: list[tuple[str, str]]
) -> None:
    rows = conn.execute("PRAGMA table_info(taxonomy_map);").fetchall()
    existing = {row["name"] for row in rows}
    for col_name, col_type in required:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE taxonomy_map ADD COLUMN {col_name} {col_type};")
