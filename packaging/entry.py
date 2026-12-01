"""PyInstaller entry point (the package's own ``__main__`` uses a relative-friendly import)."""

import sys

from airtap_sync.cli import main

if __name__ == "__main__":
    sys.exit(main())
