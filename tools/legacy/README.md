# Importing the old spreadsheet history

The old system kept one Excel workbook per account (one tab per month). These scripts turn them
into the new system's units, meters, starting readings and read-only history.

1. **Read the workbooks** (one JSON per workbook, named `<folder>|<file>.json`):
   `python parse_workbook.py "<workbook>.xlsx" > "extract/<folder>|<file>.json"`
   It finds values by their labels, so it handles every layout used since 2016.
2. **Build the dataset:** `python build_dataset.py extract/ out/`
   writes `accounts.json`, `mapping.csv` (workbook → account), `exceptions.csv` (what needs a look)
   and `periods.csv` (rates posted each month). Copies and samples to skip, and combined units,
   are listed at the top of the script.
3. **Set up the new system:** in the app, Settings → Set up from the old data → upload `accounts.json`. Or from the repository root,
   `RBRA_DATA_DIR=<data dir> python importer.py out/accounts.json`
   Running it again updates units without duplicating them; nothing billed in the new system is touched.

How it carries over (version 2): no balances are carried. Every account opens at zero on the go-live date
(1 January 2027), because all old collectibles are treated as settled. Each meter's starting reading is the last
"current reading" on the old bills, the account holder history comes from the names on file, and every old
statement is kept as read-only history on the unit's page. `tests.py` in the repository root checks this on made-up data.

The extracted data contains residents' names and balances, so keep it out of the repository.
