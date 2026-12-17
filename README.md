# RBRA Utilities Billing

A small web app for the Residences at Brent Residents Association to read meters, compute
electricity / water / LPG bills, archive each month, and track payments. It runs on one office PC.
Phones and tablets on the same Wi-Fi use it in the browser, with no app store install.

Everything is stored in one SQLite file (`data/rbra.db`) plus meter photos (`data/photos/`).
No cloud account or paid service is needed.

## 1. Install

**Most people: use the installers** (no Python, no Terminal). See [INSTALL.md](INSTALL.md):
`RBRA-Billing-Setup.exe` for Windows, `RBRA-Billing-Mac.dmg` for Mac, and Add to Home Screen on phones.
New installers are built automatically by GitHub Actions on every push to `main` and published as a GitHub Release (version 1.0.N).

### Running from source (developers)

It is a web app. One computer, Windows or Mac, runs it, and every other device uses it in a web browser
(Chrome, Edge, Safari, Firefox): other PCs, Macs, phones and tablets. Only the computer running it needs Python.

### Windows
1. Install **Python 3.10 or newer** from https://www.python.org/downloads/. Tick **"Add python.exe to PATH"** during install.
2. Unzip this folder somewhere permanent, e.g. `C:\RBRA-Billing`.
3. Double-click **`start_windows.bat`**. The first run installs what it needs (needs internet once), then the browser opens.
4. If Windows Firewall asks, click **Allow** for private networks (needed for phones).

### Mac
1. Install **Python 3.10 or newer** from https://www.python.org/downloads/ (the macOS installer).
2. Unzip this folder somewhere permanent, e.g. your Documents folder.
3. Double-click **`start_mac.command`**. A Terminal window opens. The first run installs what it needs, then the browser opens.

   **If macOS blocks it** ("cannot be opened", "could not verify… free of malware", or "Apple could not verify"):
   macOS puts a quarantine flag on every file downloaded from the internet that isn't signed by a registered developer.
   Clear the flag for this folder only, which leaves Gatekeeper on for everything else:
   * Open **Terminal** (Applications → Utilities), type `xattr -dr com.apple.quarantine ` (with a space at the end),
     **drag the `rbra-billing` folder onto the Terminal window** to fill in its path, and press Return.
     Then double-click `start_mac.command` again.
   * Or open **System Settings → Privacy & Security**, scroll down to the message about `start_mac.command`, and click **Open Anyway**.

   **Or skip the script and start it by typing.** In Terminal:
   ```
   cd ~/Documents/rbra-billing        # or type "cd " and drag the folder in
   python3 -m venv .venv              # first time only
   .venv/bin/pip install -r requirements.txt   # first time only
   .venv/bin/python app.py
   ```
   Then open http://localhost:5000. Next time, only the `cd` line and the last line are needed.
   * If double-clicking says "permission denied", run `chmod +x start_mac.command` in that folder once.
4. If macOS asks whether Python may accept incoming network connections, click **Allow** (needed for phones).
5. Keep the Mac awake while it serves (System Settings → Displays/Energy → prevent sleeping when the display is off).

### Both
* Create the administrator account on the first screen.
* The launcher window shows two addresses: one for this computer (`http://localhost:5000`) and one for
  phones on the same Wi-Fi (e.g. `http://192.168.1.20:5000`). Keep the window open while using the app, and close it to stop.
* On a phone, open that address and use **Add to Home Screen** for an app-like icon.
  Tip: give the computer a fixed IP in your router so the address doesn't change.
* **Moving between Windows and Mac:** the data folder (`data/`) works on both. Copy the whole folder,
  or restore a backup zip (section 6), on the other computer. Delete the `.venv` folder after copying, because the launcher rebuilds it for that system.
* Linux: run `./start.sh`.

**Try it first with demo data:** after the first start, in a terminal in this folder run
Windows: `set RBRA_DATA_DIR=data-demo` · Mac: `export RBRA_DATA_DIR=data-demo`, then
`.venv/bin/python seed_demo.py` (Windows: `.venv\Scripts\python seed_demo.py`) and start `app.py` the same way
(sign in as `admin` / `admin123`). It creates 125 units in buildings A–E plus 11
common-area meters, one finalized month and one open month. Delete `data-demo` afterwards.

## 2. Monthly workflow (mirrors the board memo)

| When | Who | Where in the app |
|---|---|---|
| Once | Admin | **Units**: add units or *Import CSV* (template provided). Pick the building (Hamilton, Hackett, Forbes, Halsema, Ogilby, Prime Bishop) and enter meter numbers and starting readings. Put common-area meters under **Common Areas**. |
| ~25th | Staff | **Billing months → Start a new billing month** (defaults: read on the 26th, bill on the 5th, due on the 20th). |
| 26th | Readers | **Read meters** on a phone: pick utility and building, take a photo of each meter, check the suggested number, and tap *Confirm & save*. The app moves to the next unread meter automatically. Or type readings from photos on the PC with *Table entry*. |
| 1st–5th | Staff | Enter the supplier bills for the month: BENECO, Brent P50,000 fixed, BAWADI, and EchoGas purchases. Optionally enter main-meter use to see system loss. |
| 5th | Staff/Admin | **Compute bills**, review, then **Finalize and issue bills** (admin). Print all bills. The month is now archived and read-only. |
| Any time | Staff | **Payments → Record payment** (prints a receipt). Partial payments and advance payments are fine. Balances carry forward. |
| 7th / 23rd | Staff | Mark supplier bills as paid on the month page. **Reports** shows payables, receivables aging and collections. |
| Monthly | Admin | **Settings → Download database backup** and keep a copy off the PC. |

## 3. How bills are computed

* Consumption = current reading − previous reading. The previous reading comes from last month,
  or from the unit's starting reading for the first month. It can be corrected, e.g. after a meter replacement.
* **Posted-rate mode (default, how the old spreadsheets billed since 2018):** each month has posted rates
  (electricity per kWh, water per cu.m., LPG price). Electricity and water = consumption × posted rate.
  Gas = consumption × 2.2774 × 2.3609 × LPG price. VAT (if the month has one) is added on current charges.
  A new month copies last month's rates; change them on the month page before computing.
* **Prorate mode (optional):** rate = supplier bill total ÷ total sub-meter consumption
  (common-area meters included). The compute summary always shows this rate next to the posted one.
* **Fixed-rate mode (optional):** consumption × rate + fixed monthly charge.
* **Minimum use (optional):** e.g. bill every residential unit at least 10 cu.m. of water.
* **Common-area meters:** carried by the association by default, or spread equally over residential units.
* **Bill total** = current charges + previous unpaid balance (or minus credit) + penalty (if enabled).
* Payments are applied to the oldest charges first (for aging). Adjustments (credits or charges) can be added per unit with a reason.

## 4. Meter photo reading

* The built-in reader (Tesseract OCR) runs **inside the phone's browser, offline and free**.
  It reads the photo, lists the numbers it found, and pre-fills the one that best fits the previous
  reading and the unit's usual use. If nothing fits, the field stays empty for the reader to type.
* **Dragging a box around the counter digits** gives much better results on cluttered meter faces.
* Every photo is kept on the unit's record (**Units → unit → Meter photos**) with month, meter, reading, who took it and when. Extra photos (e.g. a broken seal) can be uploaded there too.
* Nothing is saved until a person taps *Confirm & save*. Unusual values (lower than last month, or
  more than 3× the usual use) need an extra tick-box confirmation. The photo is stored with every reading
  and linked from the unit history, the readings table and the readings CSV for audits and disputes.
* Optional **"Ask AI to read"** button (Settings → AI meter reading): sends the photo to Anthropic's
  Claude API. Needs `pip install anthropic`, an API key from console.anthropic.com, and internet.
  Each read is a paid API call. It is off by default.

## 5. Users and roles

* **admin**: everything, including settings, users, finalizing and reopening months, and voiding payments.
* **staff**: units, readings, bills, payments, reports.
* **reader**: meter reading screens only.
Every change is written to the activity log (Settings page).

## 6. Backup and restore

* Settings → *Download database backup* gives a zip with a consistent copy of `rbra.db`. Add photos with the second button.
* Restore: stop the app, replace `data/rbra.db` with the file from the zip, then start again.
* CSV exports (units, readings, bills, payments, balances) open in Excel.

## 7. Assumptions to confirm with the board

1. **Billing month naming:** "2027-01" is the bill issued on Jan 5 for readings taken on Dec 26 (supplier bills of that month).
2. **Penalty:** 0% until the board decides. Set 10% (electricity only, or the whole balance) plus grace days in Settings.
3. **Advance payment of BENECO / deposits:** the app tracks receivables per unit and payables per supplier
   so the board can see the cash gap between the 7th and the 20th. The deposit held per unit is recorded on the unit for reference
   and can be applied with a credit adjustment.
4. **Common areas:** charged to the association by default.
5. **Water:** Brent's P50,000 fixed fee is pre-filled every month. BAWADI is entered from its bill. No minimum per unit unless set.
6. **LPG:** billed from the previous month's EchoGas purchases, prorated by gas meter use.
7. **Buildings:** Hamilton, Hackett, Forbes, Halsema, Ogilby, Prime Bishop and Common Areas (Settings → Buildings: rename, reorder, add). Prime Bishop is a normal building; per the memo its BENECO sub-account moves to RBRA only at formal turnover, so add its supplier bill to the month when that happens.
8. **Growth:** no unit limit. Import the 25 new units from CSV in July; existing units are updated, not duplicated.

## Files

`app.py` web app · `billing.py` computation and ledger · `db.py` schema and settings ·
`ai_reader.py` optional Claude reader · `static/capture.js` photo and OCR screen · `static/ocr/` offline OCR engine ·
`seed_demo.py` demo data · `tests_e2e.py` end-to-end check.
