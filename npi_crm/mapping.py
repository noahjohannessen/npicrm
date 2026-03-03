from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET

from .db import connect, upsert_taxonomy_rows


HEADER_CODE_CANDIDATES = {
    "code",
    "taxonomy code",
    "healthcare provider taxonomy code",
    "npi type code",
}

HEADER_NAME_CANDIDATES = {
    "display name",
    "common name",
    "classification",
    "provider type",
    "type name",
}

HEADER_DESCRIPTION_CANDIDATES = {
    "definition",
    "description",
    "short description",
}


def import_mapping(db_path: Path, mapping_file: Path, sheet_index: int = 3) -> int:
    ext = mapping_file.suffix.lower()
    if ext == ".csv":
        rows = _parse_csv(mapping_file)
    elif ext in {".xlsx"}:
        rows = _parse_xlsx(mapping_file, sheet_index=sheet_index)
    else:
        raise ValueError(f"Unsupported mapping file type: {mapping_file.suffix}")

    source = str(mapping_file)
    row_tuples = ((code, name, description, source) for code, name, description in rows)
    with connect(db_path) as conn:
        inserted = upsert_taxonomy_rows(conn, row_tuples)
    return inserted


def _parse_csv(mapping_file: Path) -> Iterable[tuple[str, str, str]]:
    with mapping_file.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return []
        code_key, name_key, description_key = _locate_mapping_columns(reader.fieldnames)
        out: list[tuple[str, str, str]] = []
        for row in reader:
            code = (row.get(code_key) or "").strip()
            name = (row.get(name_key) or "").strip()
            description = (row.get(description_key) or "").strip() if description_key else ""
            if code and name:
                out.append((code, name, description))
        return out


def _parse_xlsx(mapping_file: Path, sheet_index: int) -> Iterable[tuple[str, str, str]]:
    rows = list(_iter_xlsx_rows(mapping_file, sheet_index))
    if not rows:
        return []
    headers = [str(item).strip() for item in rows[0]]
    code_idx, name_idx, description_idx = _locate_mapping_column_indexes(headers)
    out: list[tuple[str, str, str]] = []
    for row in rows[1:]:
        code = _cell_value(row, code_idx)
        name = _cell_value(row, name_idx)
        description = _cell_value(row, description_idx) if description_idx is not None else ""
        if code and name:
            out.append((code, name, description))
    return out


def _locate_mapping_columns(headers: list[str]) -> tuple[str, str, str | None]:
    code_idx, name_idx, description_idx = _locate_mapping_column_indexes(headers)
    description_key = headers[description_idx] if description_idx is not None else None
    return headers[code_idx], headers[name_idx], description_key


def _locate_mapping_column_indexes(headers: list[str]) -> tuple[int, int, int | None]:
    normalized = [_normalize_header(h) for h in headers]
    code_idx = _find_first(normalized, HEADER_CODE_CANDIDATES)
    name_idx = _find_first(normalized, HEADER_NAME_CANDIDATES)
    description_idx = _find_first(normalized, HEADER_DESCRIPTION_CANDIDATES)

    if code_idx is None:
        code_idx = _find_by_keyword(normalized, ("code", "taxonomy"))
    if name_idx is None:
        name_idx = _find_by_keyword(normalized, ("name", "display", "common"))
    if description_idx is None:
        description_idx = _find_by_keyword(normalized, ("definition", "description"))

    if code_idx is None or name_idx is None:
        raise ValueError(
            "Could not locate mapping columns. Expected headers like 'Code' and 'Display Name'."
        )
    return code_idx, name_idx, description_idx


def _find_first(headers: list[str], candidates: set[str]) -> int | None:
    for idx, header in enumerate(headers):
        if header in candidates:
            return idx
    return None


def _find_by_keyword(headers: list[str], keywords: tuple[str, ...]) -> int | None:
    for idx, header in enumerate(headers):
        if any(word in header for word in keywords):
            return idx
    return None


def _normalize_header(header: str) -> str:
    header = header.strip().lower()
    return re.sub(r"\s+", " ", header)


def _cell_value(row: list[str], idx: int) -> str:
    if idx >= len(row):
        return ""
    return str(row[idx]).strip()


def _iter_xlsx_rows(path: Path, sheet_index: int) -> Iterable[list[str]]:
    ns = {
        "a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "p": "http://schemas.openxmlformats.org/package/2006/relationships",
    }

    with zipfile.ZipFile(path) as archive:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        sheets = workbook.findall("a:sheets/a:sheet", ns)
        if not sheets:
            return []
        zero_index = max(sheet_index - 1, 0)
        if zero_index >= len(sheets):
            raise ValueError(
                f"Sheet index {sheet_index} is out of range. Workbook has {len(sheets)} sheet(s)."
            )
        sheet = sheets[zero_index]
        rel_id = sheet.attrib.get(
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        )
        if not rel_id:
            raise ValueError("Could not resolve sheet relationship id in workbook.")

        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        rel_map = {
            rel.attrib["Id"]: rel.attrib["Target"] for rel in rels.findall("p:Relationship", ns)
        }
        target = rel_map.get(rel_id)
        if not target:
            raise ValueError("Could not resolve workbook relationship target for sheet.")
        if not target.startswith("xl/"):
            target = f"xl/{target.lstrip('/')}"

        shared_strings = _read_shared_strings(archive, ns)
        sheet_xml = ET.fromstring(archive.read(target))

        for row in sheet_xml.findall(".//a:sheetData/a:row", ns):
            indexed_cells: dict[int, str] = {}
            max_col = 0
            for cell in row.findall("a:c", ns):
                ref = cell.attrib.get("r", "")
                col_idx = _column_to_index(ref)
                max_col = max(max_col, col_idx)
                indexed_cells[col_idx] = _read_cell_value(cell, shared_strings, ns)
            if max_col == 0:
                continue
            values = [indexed_cells.get(i, "") for i in range(1, max_col + 1)]
            if any(value.strip() for value in values):
                yield values


def _read_shared_strings(archive: zipfile.ZipFile, ns: dict[str, str]) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
    values: list[str] = []
    for string_item in root.findall("a:si", ns):
        parts = [text_node.text or "" for text_node in string_item.findall(".//a:t", ns)]
        values.append("".join(parts))
    return values


def _read_cell_value(cell: ET.Element, shared_strings: list[str], ns: dict[str, str]) -> str:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        text_node = cell.find("a:is/a:t", ns)
        return text_node.text.strip() if text_node is not None and text_node.text else ""
    value_node = cell.find("a:v", ns)
    if value_node is None or value_node.text is None:
        return ""
    raw = value_node.text.strip()
    if cell_type == "s":
        if raw.isdigit():
            idx = int(raw)
            if 0 <= idx < len(shared_strings):
                return shared_strings[idx].strip()
        return raw
    return raw


def _column_to_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    if not letters:
        return 0
    value = 0
    for ch in letters:
        value = value * 26 + (ord(ch) - ord("A") + 1)
    return value
