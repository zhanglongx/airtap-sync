"""Build the single-file executable with PyInstaller into ``dist/``.

Run from anywhere:  python packaging/build.py
The executable is built for the platform it is run on (build on Windows for a Windows exe).
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(ROOT / "build"),
        str(ROOT / "packaging" / "airtap-sync.spec"),
    ]
    return subprocess.call(command, cwd=ROOT / "packaging")


if __name__ == "__main__":
    sys.exit(main())
