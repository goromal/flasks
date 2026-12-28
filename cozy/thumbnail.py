"""Small JPEG previews for the queue gallery.

A result PNG is megabytes; its gallery tile is 120 CSS pixels wide. Serving
the PNG for the tile makes the Queue tab's load time grow with every finished
job, so the tile gets one of these and the PNG is fetched only on click.
"""
import io

from PIL import Image, ImageOps

# Three times the tile's CSS width, so it stays sharp on a phone's display.
WIDTH = 360
MAX_HEIGHT = 1440
QUALITY = 80


def make(path):
    """JPEG bytes of a preview of the image at ``path``; never upscales.

    Raises OSError or ValueError (or Pillow's DecompressionBombError) when the
    file is not a usable image."""
    out = io.BytesIO()
    with Image.open(path) as img:
        small = ImageOps.exif_transpose(img).convert("RGB")
        small.thumbnail((WIDTH, MAX_HEIGHT))
        small.save(out, format="JPEG", quality=QUALITY)
    return out.getvalue()
