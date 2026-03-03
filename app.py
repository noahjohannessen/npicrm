from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import urllib.parse
import uuid
from pathlib import Path

from flask import Flask, flash, redirect, render_template, request, url_for

from npi_crm.db import connect, init_db
from npi_crm.importer import import_npi_csv
from npi_crm.mapping import import_mapping
from npi_crm.sync import sync_all_weekly, sync_latest_weekly


PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("NPI_CRM_DATA_DIR", PROJECT_ROOT / "data"))
DB_PATH = Path(os.getenv("NPI_CRM_DB_PATH", DATA_DIR / "npi_crm.db"))
DOWNLOAD_DIR = DATA_DIR / "downloads"
DEFAULT_MAPPING_PATH = Path(
    os.getenv("NPI_CRM_DEFAULT_MAPPING", "/Users/noah/Downloads/nucc_taxonomy_250.csv")
)
PAGE_SIZE = 50
STATUS_OPTIONS = ["new", "contacted", "qualified", "disqualified", "not_interested", "closed"]
FILTER_COLUMNS = [
    "name",
    "enumeration_date",
    "address",
    "state",
    "phone",
    "type",
    "status",
    "last_action",
]
FILTER_TEXT_FIELDS = [
    "name",
    "enumeration_date",
    "address",
    "state",
    "phone",
    "type",
    "status_filter",
    "last_action",
]


def _auto_import_default_mapping() -> None:
    if not DEFAULT_MAPPING_PATH.exists():
        return
    try:
        import_mapping(DB_PATH, DEFAULT_MAPPING_PATH, sheet_index=3)
    except Exception as exc:
        print(f"Warning: automatic taxonomy mapping import failed: {exc}")


def _normalize_crm_statuses() -> None:
    with connect(DB_PATH) as conn:
        conn.execute("UPDATE provider_crm SET status = 'new' WHERE status = 'researching';")


def create_app() -> Flask:
    init_db(DB_PATH)
    _auto_import_default_mapping()
    _normalize_crm_statuses()
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.getenv("NPI_CRM_SECRET_KEY", "dev-only-change-me")

    def google_search_url(query: str) -> str:
        cleaned = " ".join((query or "").split())
        if not cleaned:
            return ""
        return f"https://www.google.com/search?q={urllib.parse.quote_plus(cleaned)}"

    def join_non_empty(parts: list[str]) -> str:
        return " ".join(part.strip() for part in parts if part and part.strip())

    def default_filter_state() -> dict[str, object]:
        state: dict[str, object] = {field: "" for field in FILTER_TEXT_FIELDS}
        for column in FILTER_COLUMNS:
            state[f"{column}_in"] = []
        return state

    def load_filter_state(state_id: str | None) -> tuple[str, dict[str, object]]:
        if state_id:
            with connect(DB_PATH) as conn:
                row = conn.execute(
                    "SELECT state_json FROM ui_filter_states WHERE id = ?",
                    (state_id,),
                ).fetchone()
            if row:
                try:
                    parsed = json.loads(row["state_json"])
                    if isinstance(parsed, dict):
                        merged = default_filter_state()
                        merged.update(parsed)
                        return state_id, merged
                except json.JSONDecodeError:
                    pass

        new_id = uuid.uuid4().hex[:12]
        state = default_filter_state()
        with connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ui_filter_states(id, state_json, updated_at)
                VALUES (?, ?, datetime('now'))
                """,
                (new_id, json.dumps(state)),
            )
        return new_id, state

    def save_filter_state(state_id: str, state: dict[str, object]) -> None:
        with connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO ui_filter_states(id, state_json, updated_at)
                VALUES (?, ?, datetime('now'))
                """,
                (state_id, json.dumps(state)),
            )

    def index_url(**updates: object) -> str:
        params: dict[str, object] = {
            "s": request.args.get("s", ""),
            "view": request.args.get("view", "all"),
            "sort": request.args.get("sort", "enumeration_date"),
            "direction": request.args.get("direction", "desc"),
            "page": request.args.get("page", "1"),
        }
        params.update(updates)
        return url_for("index", **params)

    app.jinja_env.globals["google_search_url"] = google_search_url
    app.jinja_env.globals["join_non_empty"] = join_non_empty
    app.jinja_env.globals["index_url"] = index_url

    @app.get("/")
    def index():
        state_id, filter_state = load_filter_state((request.args.get("s") or "").strip())

        view = (request.args.get("view") or "all").strip().lower()
        if view not in {"all", "contacted"}:
            view = "all"

        name_filter = str(filter_state.get("name", "")).strip()
        enumeration_date_filter = str(filter_state.get("enumeration_date", "")).strip()
        address_filter = str(filter_state.get("address", "")).strip()
        state_filter = str(filter_state.get("state", "")).strip().upper()
        phone_filter = str(filter_state.get("phone", "")).strip()
        type_filter = str(filter_state.get("type", "")).strip()
        status_filter = str(filter_state.get("status_filter", "")).strip().lower()
        last_action_filter = str(filter_state.get("last_action", "")).strip()
        selected_in = {
            column: [
                str(item).strip()
                for item in (filter_state.get(f"{column}_in", []) or [])
                if str(item).strip()
            ]
            for column in FILTER_COLUMNS
        }

        effective_status_filter = "contacted" if view == "contacted" else status_filter

        sort = (request.args.get("sort") or "enumeration_date").strip().lower()
        direction = (request.args.get("direction") or "desc").strip().lower()
        if direction not in {"asc", "desc"}:
            direction = "desc"

        enumeration_date_sort_expr = (
            "CASE "
            "WHEN p.enumeration_date GLOB '??/??/????' THEN "
            "substr(p.enumeration_date, 7, 4) || '-' || substr(p.enumeration_date, 1, 2) || '-' || substr(p.enumeration_date, 4, 2) "
            "WHEN p.enumeration_date GLOB '????-??-??' THEN p.enumeration_date "
            "ELSE '' END"
        )

        sort_expressions = {
            "name": "LOWER(p.organization_name)",
            "enumeration_date": enumeration_date_sort_expr,
            "address": "LOWER(COALESCE(NULLIF(p.practice_address1, ''), NULLIF(p.mailing_address1, ''), '') || ' ' || COALESCE(NULLIF(p.practice_city, ''), NULLIF(p.mailing_city, ''), ''))",
            "state": "LOWER(COALESCE(NULLIF(p.practice_state, ''), NULLIF(p.mailing_state, ''), ''))",
            "phone": "COALESCE(NULLIF(p.practice_phone, ''), NULLIF(p.mailing_phone, ''), NULLIF(p.authorized_official_phone, ''), '')",
            "type": "LOWER(COALESCE(tm.common_name, p.taxonomy_common_name, p.taxonomy_group_primary, p.taxonomy_code_primary, ''))",
            "status": "LOWER(COALESCE(c.status, 'new'))",
            "last_action": "COALESCE(la.last_action_date, '')",
            "updated": "COALESCE(c.updated_at, p.updated_at)",
        }
        if sort not in sort_expressions:
            sort = "enumeration_date"
        order_clause = f"{sort_expressions[sort]} {'ASC' if direction == 'asc' else 'DESC'}, LOWER(p.organization_name) ASC"

        page = max(int(request.args.get("page", "1")), 1)
        offset = (page - 1) * PAGE_SIZE

        where = []
        params: list[object] = []
        state_expr = "COALESCE(NULLIF(p.practice_state, ''), NULLIF(p.mailing_state, ''), '')"
        address_expr = "COALESCE(NULLIF(p.practice_address1, ''), NULLIF(p.mailing_address1, ''), '') || ' ' || COALESCE(NULLIF(p.practice_city, ''), NULLIF(p.mailing_city, ''), '') || ' ' || COALESCE(NULLIF(p.practice_postal_code, ''), NULLIF(p.mailing_postal_code, ''), '')"
        taxonomy_expr = "COALESCE(tm.common_name, p.taxonomy_common_name, p.taxonomy_group_primary, p.taxonomy_code_primary, '')"
        phone_expr = "COALESCE(NULLIF(p.practice_phone, ''), NULLIF(p.mailing_phone, ''), NULLIF(p.authorized_official_phone, ''), '')"
        person_name_expr = "TRIM(COALESCE(p.authorized_official_first_name, '') || ' ' || COALESCE(p.authorized_official_last_name, ''))"

        if name_filter:
            where.append(f"(p.organization_name LIKE ? OR p.npi LIKE ? OR {person_name_expr} LIKE ?)")
            params.extend([f"%{name_filter}%", f"%{name_filter}%", f"%{name_filter}%"])
        if selected_in["name"]:
            placeholders = ",".join("?" for _ in selected_in["name"])
            where.append(f"(p.organization_name IN ({placeholders}) OR {person_name_expr} IN ({placeholders}))")
            params.extend(selected_in["name"])
            params.extend(selected_in["name"])
        if enumeration_date_filter:
            where.append("p.enumeration_date LIKE ?")
            params.append(f"%{enumeration_date_filter}%")
        if selected_in["enumeration_date"]:
            placeholders = ",".join("?" for _ in selected_in["enumeration_date"])
            where.append(f"p.enumeration_date IN ({placeholders})")
            params.extend(selected_in["enumeration_date"])
        if address_filter:
            where.append(f"{address_expr} LIKE ?")
            params.append(f"%{address_filter}%")
        if selected_in["address"]:
            placeholders = ",".join("?" for _ in selected_in["address"])
            where.append(
                "COALESCE(NULLIF(p.practice_address1, ''), NULLIF(p.mailing_address1, ''), '') "
                f"IN ({placeholders})"
            )
            params.extend(selected_in["address"])
        if state_filter:
            where.append(f"{state_expr} LIKE ?")
            params.append(f"%{state_filter}%")
        if selected_in["state"]:
            placeholders = ",".join("?" for _ in selected_in["state"])
            where.append(f"{state_expr} IN ({placeholders})")
            params.extend(selected_in["state"])
        if phone_filter:
            where.append(f"{phone_expr} LIKE ?")
            params.append(f"%{phone_filter}%")
        if selected_in["phone"]:
            placeholders = ",".join("?" for _ in selected_in["phone"])
            where.append(f"{phone_expr} IN ({placeholders})")
            params.extend(selected_in["phone"])
        if type_filter:
            where.append(f"{taxonomy_expr} LIKE ?")
            params.append(f"%{type_filter}%")
        if selected_in["type"]:
            placeholders = ",".join("?" for _ in selected_in["type"])
            where.append(f"{taxonomy_expr} IN ({placeholders})")
            params.extend(selected_in["type"])
        if effective_status_filter:
            where.append("c.status = ?")
            params.append(effective_status_filter)
        if selected_in["status"] and view != "contacted":
            placeholders = ",".join("?" for _ in selected_in["status"])
            where.append(f"c.status IN ({placeholders})")
            params.extend(selected_in["status"])
        if last_action_filter:
            where.append("la.last_action_date LIKE ?")
            params.append(f"%{last_action_filter}%")
        if selected_in["last_action"]:
            placeholders = ",".join("?" for _ in selected_in["last_action"])
            where.append(f"la.last_action_date IN ({placeholders})")
            params.extend(selected_in["last_action"])
        where_clause = f"WHERE {' AND '.join(where)}" if where else ""

        from_clause = """
            FROM providers p
            LEFT JOIN provider_crm c ON c.npi = p.npi
            LEFT JOIN taxonomy_map tm ON tm.code = p.taxonomy_code_primary
            LEFT JOIN (
                SELECT npi, MAX(action_date) AS last_action_date
                FROM provider_actions
                GROUP BY npi
            ) la ON la.npi = p.npi
        """

        with connect(DB_PATH) as conn:
            providers = conn.execute(
                f"""
                SELECT
                    p.*,
                    c.status,
                    c.notes,
                    c.last_touched_at,
                    la.last_action_date,
                    COALESCE(tm.common_name, p.taxonomy_common_name, p.taxonomy_group_primary, p.taxonomy_code_primary, '') AS taxonomy_display,
                    COALESCE(tm.description, '') AS taxonomy_description
                {from_clause}
                {where_clause}
                ORDER BY {order_clause}
                LIMIT ? OFFSET ?;
                """,
                (*params, PAGE_SIZE, offset),
            ).fetchall()

            count_row = conn.execute(
                f"""
                SELECT COUNT(*) AS total
                {from_clause}
                {where_clause};
                """,
                params,
            ).fetchone()
            total = count_row["total"] if count_row else 0
            imports = conn.execute(
                """
                SELECT file_key, end_date, imported_at, status, entity2_count
                FROM source_imports
                ORDER BY end_date DESC, imported_at DESC
                """
            ).fetchall()
            filter_options = {
                "name": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT value
                        FROM (
                            SELECT organization_name AS value
                            FROM providers
                            WHERE organization_name IS NOT NULL AND organization_name <> ''
                            UNION
                            SELECT TRIM(COALESCE(authorized_official_first_name, '') || ' ' || COALESCE(authorized_official_last_name, '')) AS value
                            FROM providers
                            WHERE TRIM(COALESCE(authorized_official_first_name, '') || ' ' || COALESCE(authorized_official_last_name, '')) <> ''
                        ) names
                        GROUP BY value
                        ORDER BY value
                        LIMIT 300
                        """
                    ).fetchall()
                ],
                "enumeration_date": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT enumeration_date AS value
                        FROM providers
                        WHERE enumeration_date IS NOT NULL AND enumeration_date <> ''
                        GROUP BY enumeration_date
                        ORDER BY
                            CASE
                                WHEN enumeration_date GLOB '??/??/????' THEN
                                    substr(enumeration_date, 7, 4) || '-' || substr(enumeration_date, 1, 2) || '-' || substr(enumeration_date, 4, 2)
                                WHEN enumeration_date GLOB '????-??-??' THEN enumeration_date
                                ELSE ''
                            END DESC
                        LIMIT 300
                        """
                    ).fetchall()
                ],
                "address": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT COALESCE(NULLIF(practice_address1, ''), NULLIF(mailing_address1, '')) AS value
                        FROM providers
                        WHERE COALESCE(NULLIF(practice_address1, ''), NULLIF(mailing_address1, '')) IS NOT NULL
                          AND COALESCE(NULLIF(practice_address1, ''), NULLIF(mailing_address1, '')) <> ''
                        GROUP BY value
                        ORDER BY value
                        LIMIT 300
                        """
                    ).fetchall()
                ],
                "state": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT COALESCE(NULLIF(practice_state, ''), NULLIF(mailing_state, '')) AS value
                        FROM providers
                        WHERE COALESCE(NULLIF(practice_state, ''), NULLIF(mailing_state, '')) IS NOT NULL
                          AND COALESCE(NULLIF(practice_state, ''), NULLIF(mailing_state, '')) <> ''
                        GROUP BY value
                        ORDER BY value
                        LIMIT 300
                        """
                    ).fetchall()
                ],
                "phone": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT COALESCE(NULLIF(practice_phone, ''), NULLIF(mailing_phone, ''), NULLIF(authorized_official_phone, '')) AS value
                        FROM providers
                        WHERE COALESCE(NULLIF(practice_phone, ''), NULLIF(mailing_phone, ''), NULLIF(authorized_official_phone, '')) IS NOT NULL
                          AND COALESCE(NULLIF(practice_phone, ''), NULLIF(mailing_phone, ''), NULLIF(authorized_official_phone, '')) <> ''
                        GROUP BY value
                        ORDER BY value
                        LIMIT 300
                        """
                    ).fetchall()
                ],
                "type": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT COALESCE(tm.common_name, p.taxonomy_common_name, p.taxonomy_group_primary, p.taxonomy_code_primary) AS value
                        FROM providers p
                        LEFT JOIN taxonomy_map tm ON tm.code = p.taxonomy_code_primary
                        WHERE COALESCE(tm.common_name, p.taxonomy_common_name, p.taxonomy_group_primary, p.taxonomy_code_primary) IS NOT NULL
                          AND COALESCE(tm.common_name, p.taxonomy_common_name, p.taxonomy_group_primary, p.taxonomy_code_primary) <> ''
                        GROUP BY value
                        ORDER BY value
                        LIMIT 300
                        """
                    ).fetchall()
                ],
                "status": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT status AS value
                        FROM provider_crm
                        WHERE status IS NOT NULL AND status <> ''
                        GROUP BY status
                        ORDER BY status
                        LIMIT 300
                        """
                    ).fetchall()
                ],
                "last_action": [
                    row["value"]
                    for row in conn.execute(
                        """
                        SELECT action_date AS value
                        FROM provider_actions
                        WHERE action_date IS NOT NULL AND action_date <> ''
                        GROUP BY action_date
                        ORDER BY action_date DESC
                        LIMIT 300
                        """
                    ).fetchall()
                ],
            }

        total_pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
        return render_template(
            "index.html",
            providers=providers,
            state_id=state_id,
            view=view,
            name_filter=name_filter,
            enumeration_date_filter=enumeration_date_filter,
            address_filter=address_filter,
            state_filter=state_filter,
            phone_filter=phone_filter,
            type_filter=type_filter,
            status_filter=effective_status_filter,
            last_action_filter=last_action_filter,
            sort=sort,
            direction=direction,
            statuses=STATUS_OPTIONS,
            filter_options=filter_options,
            selected_in=selected_in,
            page=page,
            total_pages=total_pages,
            total=total,
            imports=imports,
        )

    @app.post("/filters/apply")
    def apply_filters():
        state_id = (request.form.get("s") or "").strip() or uuid.uuid4().hex[:12]
        state = default_filter_state()
        for field in FILTER_TEXT_FIELDS:
            state[field] = (request.form.get(field) or "").strip()
        for column in FILTER_COLUMNS:
            raw = (request.form.get(f"{column}_in") or "").strip()
            values = [part.strip() for part in raw.split("||") if part.strip()]
            state[f"{column}_in"] = values
        save_filter_state(state_id, state)

        view = (request.form.get("view") or "all").strip().lower()
        sort = (request.form.get("sort") or "enumeration_date").strip().lower()
        direction = (request.form.get("direction") or "desc").strip().lower()
        return redirect(
            url_for(
                "index",
                s=state_id,
                view=view,
                sort=sort,
                direction=direction,
                page=1,
            )
        )

    @app.get("/filters/clear")
    def clear_filters():
        state_id = (request.args.get("s") or "").strip()
        if not state_id:
            state_id = uuid.uuid4().hex[:12]
        save_filter_state(state_id, default_filter_state())
        view = (request.args.get("view") or "all").strip().lower()
        sort = (request.args.get("sort") or "enumeration_date").strip().lower()
        direction = (request.args.get("direction") or "desc").strip().lower()
        return redirect(
            url_for(
                "index",
                s=state_id,
                view=view,
                sort=sort,
                direction=direction,
                page=1,
            )
        )

    @app.get("/provider/<npi>")
    def provider_detail(npi: str):
        next_url = (request.args.get("next") or url_for("index")).strip()
        with connect(DB_PATH) as conn:
            provider = conn.execute(
                """
                SELECT
                    p.*,
                    c.status,
                    c.notes,
                    c.last_touched_at,
                    COALESCE(tm.common_name, p.taxonomy_common_name, p.taxonomy_group_primary, p.taxonomy_code_primary, '') AS taxonomy_display
                FROM providers p
                LEFT JOIN provider_crm c ON c.npi = p.npi
                LEFT JOIN taxonomy_map tm ON tm.code = p.taxonomy_code_primary
                WHERE p.npi = ?;
                """,
                (npi,),
            ).fetchone()
            if not provider:
                flash(f"NPI {npi} was not found.", "error")
                return redirect(url_for("index"))
            actions = conn.execute(
                """
                SELECT id, action_date, action_type, details, created_at
                FROM provider_actions
                WHERE npi = ?
                ORDER BY action_date DESC, id DESC
                LIMIT 200;
                """,
                (npi,),
            ).fetchall()
        return render_template(
            "provider.html",
            provider=provider,
            actions=actions,
            statuses=STATUS_OPTIONS,
            today=dt.date.today().isoformat(),
            next_url=next_url,
        )

    @app.post("/provider/<npi>/crm")
    def update_provider_crm(npi: str):
        status = (request.form.get("status") or "new").strip().lower()
        notes = (request.form.get("notes") or "").strip()
        next_url = (request.form.get("next_url") or "").strip()
        if status not in STATUS_OPTIONS:
            status = "new"
        with connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO provider_crm(npi, status, notes, last_touched_at, updated_at)
                VALUES (?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(npi) DO UPDATE SET
                    status = excluded.status,
                    notes = excluded.notes,
                    last_touched_at = excluded.last_touched_at,
                    updated_at = excluded.updated_at;
                """,
                (npi, status, notes),
            )
        flash("CRM details saved.", "success")
        if next_url:
            return redirect(url_for("provider_detail", npi=npi, next=next_url))
        return redirect(url_for("provider_detail", npi=npi))

    @app.post("/provider/<npi>/actions")
    def add_action(npi: str):
        action_type = (request.form.get("action_type") or "").strip()
        details = (request.form.get("details") or "").strip()
        action_date = (request.form.get("action_date") or dt.date.today().isoformat()).strip()
        next_url = (request.form.get("next_url") or "").strip()
        if not action_type:
            flash("Action type is required.", "error")
            if next_url:
                return redirect(url_for("provider_detail", npi=npi, next=next_url))
            return redirect(url_for("provider_detail", npi=npi))
        with connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO provider_actions(npi, action_date, action_type, details)
                VALUES (?, ?, ?, ?);
                """,
                (npi, action_date, action_type, details),
            )
            conn.execute(
                """
                UPDATE provider_crm
                SET last_touched_at = datetime('now'), updated_at = datetime('now')
                WHERE npi = ?;
                """,
                (npi,),
            )
        flash("Action saved.", "success")
        if next_url:
            return redirect(url_for("provider_detail", npi=npi, next=next_url))
        return redirect(url_for("provider_detail", npi=npi))

    @app.post("/provider/<npi>/status")
    def update_provider_status(npi: str):
        status = (request.form.get("status") or "new").strip().lower()
        return_to = (request.form.get("return_to") or url_for("index")).strip()
        if status not in STATUS_OPTIONS:
            status = "new"
        with connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO provider_crm(npi, status, last_touched_at, updated_at)
                VALUES (?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(npi) DO UPDATE SET
                    status = excluded.status,
                    last_touched_at = excluded.last_touched_at,
                    updated_at = excluded.updated_at;
                """,
                (npi, status),
            )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return ("", 204)
        return redirect(return_to)

    @app.post("/sync")
    def sync_now():
        force = request.form.get("force") == "1"
        mode = (request.form.get("mode") or "latest").strip().lower()
        try:
            if mode == "all":
                batch = sync_all_weekly(DB_PATH, DOWNLOAD_DIR, force=force)
                flash(
                    (
                        f"Weekly sync complete. Imported {batch.imported_count} file(s), "
                        f"skipped {batch.skipped_count}, "
                        f"{batch.imported_entity2_rows:,} entity type 2 rows added/updated."
                    ),
                    "success",
                )
            else:
                result = sync_latest_weekly(DB_PATH, DOWNLOAD_DIR, force=force)
                if result.skipped:
                    flash(f"{result.weekly_file.file_key} is already imported.", "info")
                else:
                    flash(
                        (
                            f"Imported {result.weekly_file.file_key}: "
                            f"{result.summary.entity2_rows:,} entity type 2 rows."
                        ),
                        "success",
                    )
        except Exception as exc:
            flash(f"Sync failed: {exc}", "error")
        return redirect(url_for("index"))

    @app.post("/mapping/import")
    def import_mapping_route():
        file_path = Path((request.form.get("mapping_file") or "").strip())
        sheet_index = int(request.form.get("sheet_index", "3"))
        if not file_path.exists():
            flash(f"Mapping file not found: {file_path}", "error")
            return redirect(url_for("index"))
        try:
            count = import_mapping(DB_PATH, file_path, sheet_index=sheet_index)
            flash(f"Imported {count:,} taxonomy mapping row(s).", "success")
        except Exception as exc:
            flash(f"Mapping import failed: {exc}", "error")
        return redirect(url_for("index"))

    return app


def _run_cli() -> int:
    parser = argparse.ArgumentParser(description="NPI CRM app")
    subparsers = parser.add_subparsers(dest="command")

    runserver = subparsers.add_parser("runserver", help="Run the web app.")
    runserver.add_argument("--host", default="127.0.0.1")
    runserver.add_argument("--port", type=int, default=8000)
    runserver.add_argument("--debug", action="store_true")

    sync_parser = subparsers.add_parser("sync", help="Sync latest CMS weekly incremental file.")
    sync_parser.add_argument("--force", action="store_true", help="Import even if previously imported.")

    sync_all_parser = subparsers.add_parser(
        "sync-all", help="Sync all CMS weekly incremental files (oldest to newest)."
    )
    sync_all_parser.add_argument(
        "--force", action="store_true", help="Re-import files even if previously imported."
    )

    local_parser = subparsers.add_parser("import-local", help="Import a local npidata_pfile CSV.")
    local_parser.add_argument("--csv", required=True, dest="csv_path", help="Path to CSV.")
    local_parser.add_argument(
        "--source-file",
        default="local_import",
        help="Source label stored with imported rows.",
    )

    map_parser = subparsers.add_parser(
        "import-mapping", help="Import taxonomy mapping from CSV/XLSX."
    )
    map_parser.add_argument("--file", required=True, dest="mapping_file")
    map_parser.add_argument("--sheet-index", type=int, default=3)

    default_map_parser = subparsers.add_parser(
        "import-default-mapping",
        help=f"Import default taxonomy mapping from {DEFAULT_MAPPING_PATH}.",
    )
    default_map_parser.add_argument("--sheet-index", type=int, default=3)

    args = parser.parse_args()
    init_db(DB_PATH)
    _auto_import_default_mapping()
    _normalize_crm_statuses()

    if args.command == "sync":
        result = sync_latest_weekly(DB_PATH, DOWNLOAD_DIR, force=args.force)
        if result.skipped:
            print(f"Skipped: {result.weekly_file.file_key} already imported.")
        else:
            print(
                f"Imported {result.weekly_file.file_key}: "
                f"{result.summary.entity2_rows:,} entity type 2 rows"
            )
        return 0

    if args.command == "sync-all":
        batch = sync_all_weekly(DB_PATH, DOWNLOAD_DIR, force=args.force)
        print(
            f"Weekly sync complete: {batch.imported_count} imported, "
            f"{batch.skipped_count} skipped, "
            f"{batch.imported_entity2_rows:,} entity type 2 rows added/updated."
        )
        return 0

    if args.command == "import-local":
        summary = import_npi_csv(DB_PATH, Path(args.csv_path), source_file=args.source_file)
        print(f"Imported local CSV: {summary.entity2_rows:,}/{summary.total_rows:,} rows (entity type 2)")
        return 0

    if args.command == "import-mapping":
        inserted = import_mapping(DB_PATH, Path(args.mapping_file), sheet_index=args.sheet_index)
        print(f"Imported mapping rows: {inserted:,}")
        return 0

    if args.command == "import-default-mapping":
        inserted = import_mapping(DB_PATH, DEFAULT_MAPPING_PATH, sheet_index=args.sheet_index)
        print(f"Imported mapping rows: {inserted:,}")
        return 0

    app = create_app()
    host = args.host if args.command == "runserver" else "127.0.0.1"
    port = args.port if args.command == "runserver" else 8000
    debug = args.debug if args.command == "runserver" else False
    app.run(host=host, port=port, debug=debug)
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_cli())
