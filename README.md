# NPI Weekly CRM (Entity Type 2)

Local Flask app that:

- Pulls the latest **weekly incremental** NPPES file from CMS.
- Imports only **Entity Type Code = 2** providers into SQLite.
- Displays CRM fields you asked for:
  - Name
  - Enumeration date
  - Address
  - State
  - Phone number(s)
  - Personal notes/status/actions
- Keeps persistent CRM data (notes and action history) across syncs.
- Supports taxonomy code to common-name mapping import (CSV/XLSX, default sheet index 3).
- Auto-loads taxonomy mapping from `/Users/noah/Downloads/nucc_taxonomy_250.csv` when available.
- Supports click-to-sort on each main table column.
- Uses in-table column filters (Excel-style) instead of a separate filter panel.
- Includes top tabs for `All Providers` and `Contacted`.

## 1. Setup

```bash
cd "/Users/noah/Projects/NPI Viewer/From Spreadsheet"
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 2. Optional: Manual taxonomy mapping import

The app now auto-loads default mapping on startup. Manual import is only needed if you want to override the source.

Use your attached mapping sheet (sheet 3) or CSV:

```bash
python app.py import-mapping --file "/path/to/mapping.xlsx" --sheet-index 3
```

If you want to use your local NUCC file:

```bash
python app.py import-mapping --file "/Users/noah/Downloads/nucc_taxonomy_250.csv"
```

## 3. Sync latest weekly CMS incremental file

```bash
python app.py sync
```

To import historical weekly files too (oldest to newest, skipping already imported):

```bash
python app.py sync-all
```

This fetches from:
- [CMS NPPES listing](https://download.cms.gov/nppes/NPI_Files.html)

## 4. Run the app

```bash
python app.py runserver --host 127.0.0.1 --port 8000
```

Open:
- <http://127.0.0.1:8000>

## 5. Local import (if needed)

If you already downloaded a weekly CSV:

```bash
python app.py import-local --csv "/Users/noah/Downloads/NPPES_Data_Dissemination_022326_030126_Weekly/npidata_pfile_20260223-20260301.csv" --source-file "manual-local"
```

## Data storage

- SQLite DB: `data/npi_crm.db`
- Downloaded ZIPs: `data/downloads/`

## Notes

- Sync is idempotent per weekly ZIP filename (skips already-successful imports unless `--force`).
- `sync` imports only the newest weekly file; `sync-all` imports every weekly file listed on CMS.
- Provider updates from new weekly files do not erase CRM notes/actions.
- Taxonomy display order in UI:
  1. Imported mapping common name
  2. Raw taxonomy group field
  3. Raw taxonomy code
