# PyInstaller recipe for the desktop app. Run from the repository root:
#     pyinstaller packaging/desktop.spec
# Playwright brings its own hook, which adds the driver it needs.

import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent
sys.path.insert(0, str(ROOT))

from desktop import APP_ID, APP_NAME, __version__

ICON = str(ROOT / "desktop" / "assets" / "icon.png")  # Converted for each system by Pillow

analysis = Analysis(
    [str(ROOT / "packaging" / "launch.py")],
    pathex=[str(ROOT)],
    datas=[(ICON, "desktop/assets")],
    excludes=["tkinter", "PIL", "pytest"],
)
exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    exclude_binaries=True,
    name=APP_NAME,
    icon=ICON,
    console=False,
)
files = COLLECT(exe, analysis.binaries, analysis.datas, name=APP_NAME)

if sys.platform == "darwin":
    app = BUNDLE(
        files,
        name=f"{APP_NAME}.app",
        icon=ICON,
        bundle_identifier=APP_ID,
        version=__version__,
        info_plist={"NSHighResolutionCapable": True},
    )
