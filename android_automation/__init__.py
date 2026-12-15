"""android-automation MCP server — Android device control & UI automation via ADB."""

# Single source of truth for the version (pyproject reads it via setuptools attr).
__version__ = "2.2.3"

# Must precede any adbutils import: adbutils imports PIL at module load.
from . import pil_compat  # noqa: F401
from .server import main

__all__ = ["main", "__version__"]
