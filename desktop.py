"""Desktop launcher used by the Windows installer and the Mac app.

Starts the web server in the background, opens the browser, and shows a small window with
the address and QR code for phones. Closing the window stops the server.
"""
import base64
import json
import logging
import os
import socket
import sys
import threading
import urllib.request
import webbrowser

import db

os.makedirs(db.DATA_DIR, exist_ok=True)
logging.basicConfig(filename=os.path.join(db.DATA_DIR, "rbra.log"), level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("rbra")
PORT_FILE = os.path.join(db.DATA_DIR, "port.txt")


def is_ours(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1.5) as r:
            return json.load(r).get("app") == "rbra-billing"
    except Exception:
        return False


def port_free(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform != "win32":   # ignore sockets left in TIME_WAIT by the last run (as the server itself does)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def choose_port():
    """Keep the same port every time so phone bookmarks keep working."""
    try:
        saved = int(open(PORT_FILE).read().strip())
    except (OSError, ValueError):
        saved = 5000
    for p in [saved] + list(range(5000, 5021)):
        if is_ours(p):
            return p, True
        if port_free(p):
            if p != saved:
                with open(PORT_FILE, "w") as f:
                    f.write(str(p))
            return p, False
    raise RuntimeError("No free network port between 5000 and 5020.")


def mac_login_item(enable):
    """macOS: start at login via a LaunchAgent. enable=None just reports the current state."""
    plist = os.path.expanduser("~/Library/LaunchAgents/ph.rbra.billing.plist")
    if enable is None:
        return os.path.exists(plist)
    if not enable:
        if os.path.exists(plist):
            os.remove(plist)
        return False
    exe = sys.executable  # .../RBRA Billing.app/Contents/MacOS/RBRA Billing
    app_path = exe.split(".app/")[0] + ".app" if ".app/" in exe else exe
    os.makedirs(os.path.dirname(plist), exist_ok=True)
    with open(plist, "w") as f:
        f.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>ph.rbra.billing</string>
<key>ProgramArguments</key><array><string>/usr/bin/open</string><string>-a</string><string>{app_path}</string></array>
<key>RunAtLoad</key><true/>
</dict></plist>
""")
    return True


def qr_png_b64(text):
    import io
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="png", scale=6, border=2)
    return base64.b64encode(buf.getvalue()).decode()


def main():
    port, running = choose_port()
    local = f"http://localhost:{port}"
    if running:   # already open: just bring up the browser
        webbrowser.open(local)
        return

    import app as webapp
    from waitress import create_server
    server = create_server(webapp.app, host="0.0.0.0", port=port, threads=8)
    threading.Thread(target=server.run, daemon=True).start()
    log.info("server started on port %s, data in %s", port, db.DATA_DIR)
    ip = webapp.lan_ip()
    phone = f"http://{ip}:{port}" if ip else None
    threading.Timer(1.0, lambda: webbrowser.open(local)).start()

    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception:   # no GUI toolkit: keep serving until killed
        log.warning("tkinter unavailable, running headless")
        threading.Event().wait()
        return

    root = tk.Tk()
    root.title("RBRA Billing")
    root.configure(bg="white")
    root.resizable(False, False)
    blue = "#1f5f8b"

    tk.Label(root, text="RBRA Billing is running", font=("Helvetica", 17, "bold"), fg=blue, bg="white").pack(padx=24, pady=(18, 2))
    tk.Label(root, text="Keep this window open (you can minimize it).", font=("Helvetica", 11), fg="#667085", bg="white").pack()
    tk.Button(root, text="Open RBRA Billing", font=("Helvetica", 13, "bold"), command=lambda: webbrowser.open(local),
              padx=14, pady=6).pack(pady=14)

    if phone:
        tk.Label(root, text="Phones on the same Wi-Fi: scan or type", font=("Helvetica", 12), bg="white").pack()
        try:
            img = tk.PhotoImage(data=qr_png_b64(phone))
            lbl = tk.Label(root, image=img, bg="white")
            lbl.image = img
            lbl.pack(pady=4)
        except Exception as e:
            log.warning("QR failed: %s", e)
        tk.Label(root, text=phone, font=("Helvetica", 16, "bold"), bg="white").pack(pady=(0, 6))
    else:
        tk.Label(root, text="No network found. Connect this computer to Wi-Fi\nso phones can reach it, then restart.",
                 font=("Helvetica", 11), fg="#b54708", bg="white").pack(pady=8)

    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        auto = tk.BooleanVar(value=mac_login_item(None))
        tk.Checkbutton(root, text="Start automatically when this Mac starts", variable=auto, bg="white",
                       command=lambda: mac_login_item(auto.get())).pack(pady=(4, 0))

    tk.Label(root, text=f"Data folder: {db.DATA_DIR}", font=("Helvetica", 9), fg="#98a2b3", bg="white",
             wraplength=380, justify="center").pack(padx=16, pady=(8, 4))

    def quit_app():
        if messagebox.askokcancel("Stop RBRA Billing?",
                                  "Phones and other computers will not be able to use RBRA Billing until you open it again."):
            log.info("stopping")
            try:
                server.close()
            finally:
                root.destroy()
                os._exit(0)

    tk.Button(root, text="Stop RBRA Billing", command=quit_app, padx=10, pady=4).pack(pady=(4, 18))
    root.protocol("WM_DELETE_WINDOW", quit_app)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("fatal error")
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("RBRA Billing", f"RBRA Billing could not start.\nDetails are in {os.path.join(db.DATA_DIR, 'rbra.log')}")
        except Exception:
            pass
        sys.exit(1)
