"""480px JPEG thumbnails stored next to each uploaded photo under `thumbs/`."""
import io
from typing import Optional

from PIL import Image, ImageOps
import pillow_heif

pillow_heif.register_heif_opener()

THUMB_MAX_PX = 480
THUMB_QUALITY = 75


def thumb_key(object_key: str) -> str:
    return f"thumbs/{object_key}.jpg"


def make_thumbnail(data: bytes) -> Optional[bytes]:
    """JPEG bytes with the longest side <= THUMB_MAX_PX (never upscaled), or None if the data can't be decoded."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.getchannel("A"))
                image = flat
            elif image.mode != "RGB":
                image = image.convert("RGB")
            image.thumbnail((THUMB_MAX_PX, THUMB_MAX_PX), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=THUMB_QUALITY)
            return out.getvalue()
    except Exception:
        return None
