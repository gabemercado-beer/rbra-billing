# Importing the old spreadsheet history

The old system kept one Excel workbook per account (one tab per month). These scripts turn them
into the app's history so each account opens at the Total Amount Due on its last statement.

1. **Read the workbooks** (one JSON per workbook, named `<folder>|<file>.json`):
   `python parse_workbook.py "<workbook>.xlsx" > "extract/<folder>|<file>.json"`
   It finds values by their labels, so it handles every layout used since 2016.
2. **Build the dataset:** `python build_dataset.py extract/ out/`
   writes `accounts.json`, `mapping.csv` (workbook → account), `exceptions.csv` (what needs a look)
   and `periods.csv` (rates posted each month). Copies and samples to skip, and combined units,
   are listed at the top of the script.
3. **Import:** easiest in the app: Settings → Old system history → upload `accounts.json`. Or from the repository root,
   `RBRA_DATA_DIR=<data dir> python tools/legacy/import_legacy.py out/accounts.json`
   Use `--replace` to load a corrected dataset again; months billed in the app are never touched.

How balances carry over: the payment on each statement becomes a payment dated the day before that
bill. Where a statement's balance does not follow from the previous total, the difference becomes an
adjustment (and a row in exceptions.csv), so the account balance equals the printed total every month.
Imported months are finalized and cannot be reopened. Common-area meters keep readings and charges but
carry no receivable. `tests_import.py` in the repository root checks all of this on made-up data.

The extracted data contains residents' names and balances, so keep it out of the repository.
