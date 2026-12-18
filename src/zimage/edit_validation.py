"""Shared input limits and validation for image editing interfaces."""

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError


MAX_EDIT_BYTES = 20 * 1024 * 1024
MAX_EDIT_PIXELS = 16_000_000
EDIT_FORMATS = {"PNG", "JPEG", "WEBP"}


def decode_edit_image(data: bytes, label: str) -> Image.Image:
    """Decode a bounded edit image and normalize its EXIF orientation."""
    if not data or len(data) > MAX_EDIT_BYTES:
        raise ValueError(f"{label} must be a nonempty image under 20 MB")
    try:
        with Image.open(BytesIO(data)) as opened:
            if opened.format not in EDIT_FORMATS:
                raise ValueError(f"{label} must be PNG, JPEG, or WebP")
            if opened.width * opened.height > MAX_EDIT_PIXELS:
                raise ValueError(f"{label} exceeds 16 megapixels")
            opened.load()
            return ImageOps.exif_transpose(opened).copy()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Invalid {label}") from exc


def read_edit_path(path: Path, label: str) -> bytes:
    """Read a local edit image with the same byte limit as uploads."""
    if not path.is_file():
        raise ValueError(f"{label} not found")
    if path.stat().st_size > MAX_EDIT_BYTES:
        raise ValueError(f"{label} exceeds 20 MB")
    return path.read_bytes()


def validate_edit_settings(strength: float, steps: int, width: int,
                           height: int, config: dict) -> None:
    """Reject edit settings that cannot produce a valid Turbo denoising run."""
    if not 1 <= steps <= config.get("max_steps", 50):
        raise ValueError("Steps exceed configured limits")
    if not 0 < strength <= 1 or int(steps * strength) < 1:
        raise ValueError("Strength must be in (0, 1] and allow one denoising step")
    if (width < 16 or height < 16 or width % 16 or height % 16 or
            width > config.get("max_width", 4096) or height > config.get("max_height", 4096)):
        raise ValueError("Dimensions must be multiples of 16 within configured limits")
