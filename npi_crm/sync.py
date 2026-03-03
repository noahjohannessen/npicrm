from __future__ import annotations

import datetime as dt
import re
import tempfile
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .db import connect
from .importer import ImportSummary, import_npi_csv


CMS_LISTING_URL = "https://download.cms.gov/nppes/NPI_Files.html"
WEEKLY_ZIP_PATTERN = re.compile(
    r"""href=["']([^"']*NPPES_Data_Dissemination_(\d{6})_(\d{6})_Weekly(?:_V2)?\.zip)["']""",
    re.IGNORECASE,
)
NPI_CSV_PATTERN = re.compile(r"npidata_pfile_.*\.csv$", re.IGNORECASE)


@dataclass(frozen=True)
class WeeklyFile:
    file_url: str
    file_name: str
    file_key: str
    start_date: dt.date
    end_date: dt.date
    is_v2: bool


@dataclass(frozen=True)
class SyncResult:
    weekly_file: WeeklyFile
    summary: ImportSummary
    skipped: bool


@dataclass(frozen=True)
class SyncBatchResult:
    total_candidates: int
    imported_count: int
    skipped_count: int
    imported_entity2_rows: int


def sync_latest_weekly(db_path: Path, download_dir: Path, force: bool = False) -> SyncResult:
    weekly_file = discover_latest_weekly_file()
    return _sync_single_weekly(db_path, download_dir, weekly_file, force=force)


def discover_latest_weekly_file() -> WeeklyFile:
    weekly_files = discover_all_weekly_files()
    if not weekly_files:
        raise RuntimeError("No weekly incremental NPPES files were found on the CMS listing page.")
    return weekly_files[-1]


def discover_all_weekly_files() -> list[WeeklyFile]:
    request = urllib.request.Request(
        CMS_LISTING_URL,
        headers={"User-Agent": "NPI-CRM-Sync/1.0"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        html = response.read().decode("utf-8", errors="replace")

    candidates: list[WeeklyFile] = []
    for match in WEEKLY_ZIP_PATTERN.finditer(html):
        href, start_raw, end_raw = match.group(1), match.group(2), match.group(3)
        url = urllib.parse.urljoin(CMS_LISTING_URL, href)
        file_name = Path(urllib.parse.urlparse(url).path).name
        start_date = dt.datetime.strptime(start_raw, "%m%d%y").date()
        end_date = dt.datetime.strptime(end_raw, "%m%d%y").date()
        candidates.append(
            WeeklyFile(
                file_url=url,
                file_name=file_name,
                file_key=file_name,
                start_date=start_date,
                end_date=end_date,
                is_v2=file_name.upper().endswith("_V2.ZIP"),
            )
        )
    candidates.sort(key=lambda item: (item.end_date, item.start_date, item.is_v2))
    return candidates


def sync_all_weekly(db_path: Path, download_dir: Path, force: bool = False) -> SyncBatchResult:
    weekly_files = discover_all_weekly_files()
    imported_count = 0
    skipped_count = 0
    imported_entity2_rows = 0
    for weekly_file in weekly_files:
        result = _sync_single_weekly(db_path, download_dir, weekly_file, force=force)
        if result.skipped:
            skipped_count += 1
        else:
            imported_count += 1
            imported_entity2_rows += result.summary.entity2_rows
    return SyncBatchResult(
        total_candidates=len(weekly_files),
        imported_count=imported_count,
        skipped_count=skipped_count,
        imported_entity2_rows=imported_entity2_rows,
    )


def _already_imported(db_path: Path, file_key: str) -> bool:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM source_imports WHERE file_key = ? ORDER BY imported_at DESC LIMIT 1",
            (file_key,),
        ).fetchone()
    return bool(row and row["status"] == "success")


def _download_file(url: str, dest_path: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "NPI-CRM-Sync/1.0"})
    with urllib.request.urlopen(request, timeout=120) as response:
        data = response.read()
    dest_path.write_bytes(data)


def _sync_single_weekly(
    db_path: Path,
    download_dir: Path,
    weekly_file: WeeklyFile,
    force: bool,
) -> SyncResult:
    if not force and _already_imported(db_path, weekly_file.file_key):
        return SyncResult(weekly_file=weekly_file, summary=ImportSummary(0, 0), skipped=True)

    download_dir.mkdir(parents=True, exist_ok=True)
    zip_path = download_dir / weekly_file.file_name
    _download_file(weekly_file.file_url, zip_path)
    csv_path = _extract_npidata_csv(zip_path)
    try:
        summary = import_npi_csv(db_path, csv_path, source_file=weekly_file.file_name)
        _record_import(db_path, weekly_file, summary, status="success", notes=None)
        return SyncResult(weekly_file=weekly_file, summary=summary, skipped=False)
    except Exception as exc:
        _record_import(
            db_path,
            weekly_file,
            ImportSummary(total_rows=0, entity2_rows=0),
            status="failed",
            notes=str(exc),
        )
        raise
    finally:
        try:
            csv_path.unlink(missing_ok=True)
        except OSError:
            pass


def _extract_npidata_csv(zip_path: Path) -> Path:
    with zipfile.ZipFile(zip_path) as archive:
        candidates = [name for name in archive.namelist() if NPI_CSV_PATTERN.search(Path(name).name)]
        if not candidates:
            raise RuntimeError(f"No npidata_pfile CSV found inside {zip_path.name}.")
        chosen = sorted(candidates)[0]
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=".csv", prefix="npidata_", delete=False
        ) as handle:
            handle.write(archive.read(chosen))
            return Path(handle.name)


def _record_import(
    db_path: Path,
    weekly_file: WeeklyFile,
    summary: ImportSummary,
    status: str,
    notes: str | None,
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO source_imports (
                file_key,
                source_url,
                start_date,
                end_date,
                row_count,
                entity2_count,
                status,
                notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_key) DO UPDATE SET
                source_url = excluded.source_url,
                start_date = excluded.start_date,
                end_date = excluded.end_date,
                imported_at = datetime('now'),
                row_count = excluded.row_count,
                entity2_count = excluded.entity2_count,
                status = excluded.status,
                notes = excluded.notes;
            """,
            (
                weekly_file.file_key,
                weekly_file.file_url,
                weekly_file.start_date.isoformat(),
                weekly_file.end_date.isoformat(),
                summary.total_rows,
                summary.entity2_rows,
                status,
                notes,
            ),
        )
