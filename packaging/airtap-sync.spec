# PyInstaller spec for a single-file console executable.
#
#   python packaging/build.py
#
# Notes:
# - copy_metadata keeps importlib.metadata (and therefore --version) working in the bundle.
# - UTF-8 mode makes redirected output (scheduled task logs) UTF-8 instead of the ANSI code page;
#   an interactive Windows console is written to through the console API either way.
from PyInstaller.utils.hooks import copy_metadata

a = Analysis(
    ["entry.py"],
    pathex=["../src"],
    datas=copy_metadata("airtap-sync"),
    hiddenimports=[],
    excludes=["tkinter", "unittest", "pydoc", "test"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [("X utf8", None, "OPTION")],
    name="airtap-sync",
    console=True,
    upx=False,
)
