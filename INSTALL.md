# Installing RBRA Billing

One computer in the office runs RBRA Billing. Phones and other computers open it over the office Wi-Fi.

## Office computer: Windows
1. Download **RBRA-Billing-Setup.exe** and double-click it.
2. If a blue **"Windows protected your PC"** box appears: click **More info**, then **Run anyway**.
   (This shows because the installer isn't signed with a paid certificate. It is shown once.)
3. Click **Next** through the installer. Keep **"Start automatically when Windows starts"** ticked.
4. RBRA Billing opens in your browser. Create the administrator account. Done.

## Office computer: Mac (Apple Silicon: M1 or newer)
1. Download **RBRA-Billing-Mac.dmg**, open it, and drag **RBRA Billing** onto **Applications**.
2. Open **RBRA Billing** from Applications. The first time macOS says it can't verify the app:
   click **Done**, open **System Settings → Privacy & Security**, scroll down, click **Open Anyway**, and confirm.
   (This shows because the app isn't notarized with a paid Apple developer account. It is shown once.)
3. If asked "accept incoming network connections?", click **Allow** (so phones can connect).
4. Tick **"Start automatically when this Mac starts"** in the RBRA Billing window. Done.

## Phones: iPhone and Android
1. On the office computer, click **Phones** in the menu bar. It shows a QR code.
2. Scan it with the phone camera (the phone must be on the office Wi-Fi) and sign in.
3. **iPhone:** Share button → **Add to Home Screen**. **Android:** ⋮ menu → **Add to Home screen**.
The RBRA icon now opens straight to meter reading.

## Good to know
* Keep the small "RBRA Billing is running" window open (minimize it). Closing it stops the app.
* Your data stays on the office computer:
  Windows `%LOCALAPPDATA%\RBRA Billing`, Mac `~/Library/Application Support/RBRA Billing`.
  Upgrading or uninstalling does not delete it. Use **Settings → Download database backup** monthly.
* **To update:** close the RBRA Billing window, then run the new installer (Windows) or drag the new app into Applications and choose Replace (Mac). Your data is kept.

## Online (Render)
The repository includes `render.yaml`, so Render can set everything up:
1. In Render, choose **New → Blueprint** and pick this repository. It creates the web service
   (plan `0.5c-512mb`, Singapore) with a 5 GB disk at `/var/data` for the database and photos.
2. Open the site and create the first admin account (passwords need at least 10 characters online).
3. Load the old history once, from Render's **Shell** tab:
   `python tools/legacy/import_legacy.py /var/data/accounts.json`
   after uploading `accounts.json` (from the project's migration folder) to `/var/data`.
   See `tools/legacy/README.md`.
