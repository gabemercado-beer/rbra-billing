# PyInstaller spec: builds "RBRA Billing" (Windows folder app / macOS .app bundle)
import sys, os
ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
a = Analysis(
    [os.path.join(ROOT, "desktop.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "templates"), "templates"), (os.path.join(ROOT, "static"), "static")],
    hiddenimports=["waitress", "segno", "app", "billing", "db", "ai_reader"],
    excludes=["anthropic"],
)
pyz = PYZ(a.pure)
icon = os.path.join(SPECPATH, "icon.icns" if sys.platform == "darwin" else "icon.ico")
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="RBRA Billing", console=False,
          icon=icon if os.path.exists(icon) else None)
coll = COLLECT(exe, a.binaries, a.datas, name="RBRA Billing")
if sys.platform == "darwin":
    app = BUNDLE(coll, name="RBRA Billing.app", icon=icon if os.path.exists(icon) else None,
                 bundle_identifier="ph.rbra.billing",
                 info_plist={"CFBundleShortVersionString": os.environ.get("RBRA_VERSION", "1.0.0"),
                             "NSHighResolutionCapable": True,
                             "LSMinimumSystemVersion": "11.0"})
