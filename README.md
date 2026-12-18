# RBRA Billing (version 2)

The utilities billing system for The Residences at Brent Residents Association, Baguio City. It records meter
readings, works out one consolidated bill per unit every month (electricity, water and gas, itemised), emails it,
matches payments, sends reminders, and gives every unit a private page where the resident can see exactly how
their bill was made.

It follows the board's design doc, "RBRA billing system: a fresh design". The idea in one line: **nobody types a
number the system can work out.** People photograph meters, enter the supplier bills, and approve the month.
Everything else is calculated, checked and sent automatically, and anything unusual goes to a short review list.

## A month in the system

| When | Who | What happens |
|---|---|---|
| 25th | automatic | The next billing month opens, and readers get an email. |
| 26th | readers | **Read meters** on a phone: photo, the phone suggests the number, confirm. Normal readings are accepted; a reading lower than last month or far above the usual goes to the **review list** with its photo. |
| 28th | automatic | Meters still unread are estimated from their average use and marked "estimated". A real reading entered before the bills go out replaces the estimate. The next real reading corrects it automatically. |
| 1st–5th | staff | Enter the BENECO, Baguio Water District and EchoGas bills (with a photo or PDF), and the LPG price. |
| 5th | admin | The month page shows totals, rates, the check against the supplier bills and anything still blocking. **Issue and email all bills** issues every bill in one step and locks the month. |
| any day | staff / automatic | Upload the bank's CSV export: payments that carry a unit's payment reference are matched and receipted automatically. Cash is entered once, with a receipt. |
| 3 days before due | automatic | A friendly reminder to units that still owe. |
| after the due date | automatic | An overdue notice. The late penalty (a % of the whole unpaid bill, set in Settings) is added to the next bill. |

## How bills are worked out

* **Use** = this month's reading − the meter's previous reading. The previous reading is never typed: it is the
  meter's last reading (or its starting reading). A replaced meter is a new meter, so readings never go backwards.
* **Electricity** (default): the BENECO bill ÷ the kWh used by all meters, common areas included. Or a price per kWh
  entered each month (Settings).
* **Water**: Baguio Water District's residential tariff, per unit. The minimum charge (₱518 in 2026) covers the
  first 10 cu.m.; each block above has its own price per cu.m. **The block rates above 10 cu.m. still need to be
  entered in Settings › Water tariff**; until then, use above 10 cu.m. is billed at zero and the month page warns about it.
* **Gas**: factor A × factor B × the month's LPG price per gas-meter unit (2.2774 × 2.3609, as on the old bills), or
  the EchoGas purchases split by use.
* **Common areas** are calculated the same way but carried by the association: they never appear on a unit's bill.
* **Total due** = balance before this bill (after payments) + late penalty + this month's charges.
* Money lives in an append-only ledger. A balance is always the sum of its lines; corrections and voided payments are
  new lines with a reason, never edits. Issued months are locked.

## Starting point: 1 January 2027

Every account opens at ₱0 on 1 January 2027: all amounts owed under the old system are treated as settled. The old
statements (2016–2026) are kept as read-only history on each unit's page and in the resident's usage chart. Each
meter's starting reading is the last reading on its December 2026 bill, so the January 2027 bill measures use from there.

Set it up with **Settings › Set up from the old data** and upload `accounts.json` (the extracted old data; it holds
residents' names, so it is not in this repository).

## Putting it online (Render)

1. In Render: **New › Blueprint**, pick this repository. Render reads `render.yaml`: one always-on web service in
   Singapore with a 5 GB disk for the database, meter photos and supplier scans.
2. Open the service's address, create the administrator account, then:
   * **Settings › Set up from the old data**: upload `accounts.json`.
   * **Settings › Payments**: RBRA's bank account details (printed next to each unit's payment reference).
   * **Settings › Water tariff**: BWD's rates above 10 cu.m.
   * **Settings › Billing rules**: the late penalty % and grace days.
   * **Units › Upload emails and phones**: download the contact list, add the emails in Excel, upload it back.
   * **Settings › Email**: the account bills are sent from (any SMTP account works, for example Google Workspace or
     Gmail with an app password). Until it is entered, emails wait in the outbox and nothing is lost.
   * **Settings › Users**: add staff and meter readers.

   None of these is needed to start: the Overview lists whatever is still missing, with a link to where it goes.
3. The database is copied every night on the host (last 14 days). **Settings › Backup** downloads a copy.

Optional: set `ANTHROPIC_API_KEY` on the host and tick "Ask AI to read" in Settings for a second opinion on hard-to-read
meter photos (a paid call per photo). The built-in reader runs on the phone for free.

## Who sees what

* **Admin**: everything, including issuing bills, corrections, voids, settings and users.
* **Staff**: units, months, the review list, payments and reports.
* **Reader**: meter reading only.
* **Residents**: their own unit's page through its private link (no password). The link is in every bill email, and
  can be emailed again or replaced from the unit's page (a new account holder gets a new link). The page shows the
  current bill, every past bill, a 12-month usage chart, the meter photos, how each rate was worked out, every payment
  with its receipt, and a form to ask the office a question, which lands on the review list.

## For developers

Python 3.10+, Flask, SQLite. `pip install -r requirements.txt`, then `python app.py` (http://localhost:5000).
`RBRA_DATA_DIR` sets where the database and files live. `RBRA_SCHEDULER=0` turns the automatic jobs off.

| File | What it does |
|---|---|
| `db.py` | schema and settings |
| `engine.py` | readings and checks, estimates, BWD water tariff, rates, consolidated bills, ledger, payments, bank-file matching |
| `mailer.py` | email outbox and SMTP; templates in `templates/email/` |
| `scheduler.py` | the automatic jobs (runs inside the web app every 15 minutes) |
| `importer.py` | sets up units, meters, starting readings and history from `accounts.json` |
| `app.py` | the staff screens and the residents' private pages |
| `tests.py` | end-to-end checks on made-up data: `RBRA_DATA_DIR=$(mktemp -d) python tests.py` |
| `tools/legacy/` | the scripts that read the old Excel workbooks into `accounts.json` |
