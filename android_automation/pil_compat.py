"""Optional Pillow support.

Pillow is required only for image rendering: annotation overlays,
long-screenshot stitching, pixel-diff comparison and visual test reports.
``adbutils`` imports PIL at module load, so when Pillow is absent we install a
minimal stub of the PIL modules to keep the package importable. Any real image
operation then raises :class:`PillowNotInstalled`.
"""
from __future__ import annotations

import sys
import types

try:  # pragma: no cover - depends on the environment
    from PIL import Image, ImageDraw, ImageFont  # type: ignore

    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised when Pillow is absent
    PIL_AVAILABLE = False

    class PillowNotInstalled(RuntimeError):
        """Raised when an image operation is attempted without Pillow."""

    class UnidentifiedImageError(IOError):
        """Stub matching ``PIL.Image.UnidentifiedImageError``."""

    def _unavailable(*_args, **_kwargs):
        raise PillowNotInstalled(
            "Pillow is not installed; image features (annotations, long "
            "screenshots, visual comparison) are unavailable"
        )

    class _Image:
        Image = object
        UnidentifiedImageError = UnidentifiedImageError
        open = staticmethod(_unavailable)
        new = staticmethod(_unavailable)

    _pil = types.ModuleType("PIL")
    _image = types.ModuleType("PIL.Image")
    _draw = types.ModuleType("PIL.ImageDraw")
    _font = types.ModuleType("PIL.ImageFont")

    _image.Image = _Image()
    _image.UnidentifiedImageError = UnidentifiedImageError
    _image.open = _unavailable
    _image.new = _unavailable
    _draw.Draw = _unavailable
    _font.truetype = _unavailable
    _font.load_default = _unavailable
    _font.FreeTypeFont = object
    _font.ImageFont = object

    _pil.Image = _image
    _pil.ImageDraw = _draw
    _pil.ImageFont = _font
    _pil.UnidentifiedImageError = UnidentifiedImageError
    _pil.__version__ = "0.0.0-stub"

    sys.modules.setdefault("PIL", _pil)
    sys.modules.setdefault("PIL.Image", _image)
    sys.modules.setdefault("PIL.ImageDraw", _draw)
    sys.modules.setdefault("PIL.ImageFont", _font)

    Image = _image
    ImageDraw = _draw
    ImageFont = _font