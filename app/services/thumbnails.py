"""480px JPEG thumbnails stored next to each uploaded photo under `thumbs/`."""
import io
import logging
from typing import Optional

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception as error:  # optional feature: a broken wheel must not stop the API booting
    logger.warning("HEIF support unavailable, HEIC thumbnails disabled: %s", error)

THUMB_MAX_PX = 480
THUMB_QUALITY = 75
# Images above this many pixels get no thumbnail: decoding them costs hundreds of MB of RAM.
MAX_DECODE_PIXELS = 50_000_000


def thumb_key(object_key: str) -> str:
    return f"thumbs/{object_key}.jpg"


_ORIENTATION_OPS = {
    2: [Image.Transpose.FLIP_LEFT_RIGHT],
    3: [Image.Transpose.ROTATE_180],
    4: [Image.Transpose.FLIP_TOP_BOTTOM],
    5: [Image.Transpose.TRANSPOSE],
    6: [Image.Transpose.ROTATE_270],
    7: [Image.Transpose.TRANSVERSE],
    8: [Image.Transpose.ROTATE_90],
}


def _apply_orientation(image: Image.Image, orientation) -> Image.Image:
    for op in _ORIENTATION_OPS.get(orientation, []):
        image = image.transpose(op)
    return image


def make_thumbnail(data: bytes) -> Optional[bytes]:
    """JPEG bytes with the longest side <= THUMB_MAX_PX (never upscaled), or None if the data can't be decoded."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_DECODE_PIXELS:
                logger.warning("No thumbnail: image is %dx%d, over the %d pixel cap",
                               image.width, image.height, MAX_DECODE_PIXELS)
                return None
            orientation = image.getexif().get(0x0112)
            if image.format == "JPEG":
                # Let the decoder downscale by 1/2, 1/4 or 1/8 while reading.
                image.draft("RGB", (THUMB_MAX_PX * 2, THUMB_MAX_PX * 2))
            image.load()
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.getchannel("A"))
                image = flat
            elif image.mode != "RGB":
                image = image.convert("RGB")
            # Shrink first, then rotate the small image.
            image.thumbnail((THUMB_MAX_PX, THUMB_MAX_PX), Image.Resampling.LANCZOS)
            image = _apply_orientation(image, orientation)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=THUMB_QUALITY)
            return out.getvalue()
    except Exception:
        return None
