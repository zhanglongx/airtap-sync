"""airtap-sync: sync GitLab repositories between two air-gapped networks."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("airtap-sync")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"

__all__ = ["__version__"]
