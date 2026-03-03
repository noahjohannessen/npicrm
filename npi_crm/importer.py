from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .db import connect, ensure_crm_rows, taxonomy_lookup


TAXONOMY_CODE_KEYS = [f"Healthcare Provider Taxonomy Code_{i}" for i in range(1, 16)]
TAXONOMY_SWITCH_KEYS = [f"Healthcare Provider Primary Taxonomy Switch_{i}" for i in range(1, 16)]
TAXONOMY_GROUP_KEYS = [f"Healthcare Provider Taxonomy Group_{i}" for i in range(1, 16)]


@dataclass
class ImportSummary:
    total_rows: int
    entity2_rows: int


def import_npi_csv(db_path: Path, csv_path: Path, source_file: str) -> ImportSummary:
    csv.field_size_limit(2**31 - 1)
    with connect(db_path) as conn:
        taxonomy_by_code = taxonomy_lookup(conn)
        total_rows, entity2_rows = _import_with_connection(
            conn, csv_path, source_file, taxonomy_by_code
        )
        ensure_crm_rows(conn)
        return ImportSummary(total_rows=total_rows, entity2_rows=entity2_rows)


def _import_with_connection(
    conn: sqlite3.Connection,
    csv_path: Path,
    source_file: str,
    taxonomy_by_code: dict[str, str],
) -> tuple[int, int]:
    total_rows = 0
    entity2_rows = 0
    batch: list[tuple[str, ...]] = []
    upsert_sql = """
        INSERT INTO providers (
            npi,
            entity_type_code,
            organization_name,
            enumeration_date,
            practice_address1,
            practice_address2,
            practice_city,
            practice_state,
            practice_postal_code,
            mailing_address1,
            mailing_address2,
            mailing_city,
            mailing_state,
            mailing_postal_code,
            mailing_phone,
            practice_phone,
            authorized_official_phone,
            authorized_official_first_name,
            authorized_official_last_name,
            taxonomy_code_primary,
            taxonomy_group_primary,
            taxonomy_common_name,
            last_update_date,
            source_file,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(npi) DO UPDATE SET
            entity_type_code = excluded.entity_type_code,
            organization_name = excluded.organization_name,
            enumeration_date = excluded.enumeration_date,
            practice_address1 = excluded.practice_address1,
            practice_address2 = excluded.practice_address2,
            practice_city = excluded.practice_city,
            practice_state = excluded.practice_state,
            practice_postal_code = excluded.practice_postal_code,
            mailing_address1 = excluded.mailing_address1,
            mailing_address2 = excluded.mailing_address2,
            mailing_city = excluded.mailing_city,
            mailing_state = excluded.mailing_state,
            mailing_postal_code = excluded.mailing_postal_code,
            mailing_phone = excluded.mailing_phone,
            practice_phone = excluded.practice_phone,
            authorized_official_phone = excluded.authorized_official_phone,
            authorized_official_first_name = excluded.authorized_official_first_name,
            authorized_official_last_name = excluded.authorized_official_last_name,
            taxonomy_code_primary = excluded.taxonomy_code_primary,
            taxonomy_group_primary = excluded.taxonomy_group_primary,
            taxonomy_common_name = excluded.taxonomy_common_name,
            last_update_date = excluded.last_update_date,
            source_file = excluded.source_file,
            updated_at = excluded.updated_at;
    """
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            total_rows += 1
            entity_type = _clean(row.get("Entity Type Code"))
            if entity_type != "2":
                continue
            entity2_rows += 1
            taxonomy_code, taxonomy_group = _primary_taxonomy(row)
            taxonomy_name = taxonomy_by_code.get(taxonomy_code, "") if taxonomy_code else ""
            batch.append(
                (
                    _clean(row.get("NPI")),
                    entity_type,
                    _organization_name(row),
                    _clean(row.get("Provider Enumeration Date")),
                    _clean(row.get("Provider First Line Business Practice Location Address")),
                    _clean(row.get("Provider Second Line Business Practice Location Address")),
                    _clean(row.get("Provider Business Practice Location Address City Name")),
                    _clean(row.get("Provider Business Practice Location Address State Name")),
                    _clean(row.get("Provider Business Practice Location Address Postal Code")),
                    _clean(row.get("Provider First Line Business Mailing Address")),
                    _clean(row.get("Provider Second Line Business Mailing Address")),
                    _clean(row.get("Provider Business Mailing Address City Name")),
                    _clean(row.get("Provider Business Mailing Address State Name")),
                    _clean(row.get("Provider Business Mailing Address Postal Code")),
                    _clean(row.get("Provider Business Mailing Address Telephone Number")),
                    _clean(row.get("Provider Business Practice Location Address Telephone Number")),
                    _clean(row.get("Authorized Official Telephone Number")),
                    _clean(row.get("Authorized Official First Name")),
                    _clean(row.get("Authorized Official Last Name")),
                    taxonomy_code,
                    taxonomy_group,
                    taxonomy_name,
                    _clean(row.get("Last Update Date")),
                    source_file,
                )
            )
            if len(batch) >= 1000:
                conn.executemany(upsert_sql, batch)
                batch.clear()
    if batch:
        conn.executemany(upsert_sql, batch)
    return total_rows, entity2_rows


def _organization_name(row: dict[str, str]) -> str:
    return _clean(row.get("Provider Organization Name (Legal Business Name)")) or _clean(
        row.get("Provider Other Organization Name")
    )


def _primary_taxonomy(row: dict[str, str]) -> tuple[str, str]:
    for idx in range(15):
        switch = _clean(row.get(TAXONOMY_SWITCH_KEYS[idx])).upper()
        if switch == "Y":
            code = _clean(row.get(TAXONOMY_CODE_KEYS[idx]))
            group = _clean(row.get(TAXONOMY_GROUP_KEYS[idx]))
            return code, group
    for idx in range(15):
        code = _clean(row.get(TAXONOMY_CODE_KEYS[idx]))
        if code:
            group = _clean(row.get(TAXONOMY_GROUP_KEYS[idx]))
            return code, group
    return "", ""


def _clean(value: str | None) -> str:
    if not value:
        return ""
    return value.strip()
