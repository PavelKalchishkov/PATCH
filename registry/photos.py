"""Private, path-style S3 storage for registry originals."""
import logging
import threading
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_IMAGE_SIDE_PX = 8000
MAX_IMAGE_PIXELS = 25_000_000
THUMBNAIL_MAX_WIDTH = 400
THUMBNAIL_MAX_HEIGHT = 400
THUMBNAIL_JPEG_QUALITY = 80
ALLOWED_IMAGE_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})
ALLOWED_SERVED_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})

_CLIENT_LOCK = threading.Lock()
_CACHED_CLIENT = None
_CACHED_CONFIG = None


def endpoint():
    url = settings.PATCH_S3_ENDPOINT.rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.path or parts.username or parts.query or parts.fragment:
        raise ImproperlyConfigured("PATCH_S3_ENDPOINT requires an HTTPS origin")
    return url


def _client_config_key():
    return (
        endpoint(),
        settings.PATCH_S3_CA,
        settings.PATCH_S3_REGION,
        settings.PATCH_S3_KEY,
        settings.PATCH_S3_SECRET,
        str(settings.PATCH_S3_SECRET_FILE or ""),
    )


def clear_client_cache():
    global _CACHED_CLIENT, _CACHED_CONFIG
    with _CLIENT_LOCK:
        _CACHED_CLIENT = None
        _CACHED_CONFIG = None


def client():
    global _CACHED_CLIENT, _CACHED_CONFIG
    config_key = _client_config_key()
    if _CACHED_CLIENT is not None and _CACHED_CONFIG == config_key:
        return _CACHED_CLIENT
    with _CLIENT_LOCK:
        if _CACHED_CLIENT is not None and _CACHED_CONFIG == config_key:
            return _CACHED_CLIENT
        url, verify, region, access_key, secret, secret_file = config_key
        if secret_file:
            secret = Path(secret_file).read_text().strip()
        _CACHED_CLIENT = boto3.client(
            "s3",
            endpoint_url=url,
            verify=verify,
            region_name=region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=3,
                read_timeout=15,
                max_pool_connections=25,
                retries={"total_max_attempts": 2},
            ),
        )
        _CACHED_CONFIG = config_key
        return _CACHED_CLIENT


def prefix():
    return f"{endpoint()}/{settings.PATCH_S3_BUCKET}/originals/"


def sanitize_image(upload) -> tuple[bytes, str]:
    """Validate dimensions/format and re-encode as clean JPEG without EXIF/metadata."""
    position = upload.tell() if hasattr(upload, "tell") else None
    try:
        size = getattr(upload, "size", None)
        if size is not None and size > MAX_PHOTO_BYTES:
            raise ValueError("Photo file is too large")
        upload.seek(0)
        raw = upload.read(MAX_PHOTO_BYTES + 1)
        if len(raw) > MAX_PHOTO_BYTES:
            raise ValueError("Photo file is too large")
        try:
            with Image.open(BytesIO(raw)) as image:
                if image.format not in ALLOWED_IMAGE_FORMATS:
                    raise ValueError("Unsupported image format")
                width, height = image.size
                if width <= 0 or height <= 0 or max(width, height) > MAX_IMAGE_SIDE_PX or width * height > MAX_IMAGE_PIXELS:
                    raise ValueError("Image dimensions exceed limit")
                image.load()
                clean = ImageOps.exif_transpose(image)
                if clean.mode in ("RGBA", "LA") or (clean.mode == "P" and "transparency" in clean.info):
                    bg = Image.new("RGB", clean.size, (255, 255, 255))
                    rgba = clean.convert("RGBA")
                    bg.paste(rgba, mask=rgba.getchannel("A"))
                    clean = bg
                elif clean.mode != "RGB":
                    clean = clean.convert("RGB")
                out = BytesIO()
                clean.save(out, format="JPEG", quality=88, optimize=True)
                return out.getvalue(), "image/jpeg"
        except (OSError, Image.DecompressionBombError) as exc:
            raise ValueError("Invalid image") from exc
    finally:
        if position is not None:
            upload.seek(position)


def make_thumbnail(
    image_bytes: bytes,
    max_width: int = THUMBNAIL_MAX_WIDTH,
    max_height: int = THUMBNAIL_MAX_HEIGHT,
) -> bytes:
    """Create a JPEG thumbnail fitting within max_width x max_height without upscaling."""
    with Image.open(BytesIO(image_bytes)) as image:
        thumb = image.convert("RGB") if image.mode != "RGB" else image.copy()
    thumb.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)
    out = BytesIO()
    thumb.save(out, format="JPEG", quality=THUMBNAIL_JPEG_QUALITY, optimize=True)
    return out.getvalue()


def save(upload):
    key = uuid4().hex
    data, content_type = sanitize_image(upload)
    thumb = make_thumbnail(data)
    s3 = client()
    s3.put_object(
        Bucket=settings.PATCH_S3_BUCKET,
        Key=f"originals/{key}",
        Body=data,
        ContentType=content_type,
    )
    try:
        s3.put_object(
            Bucket=settings.PATCH_S3_BUCKET,
            Key=f"thumbnails/{key}",
            Body=thumb,
            ContentType="image/jpeg",
        )
    except Exception:
        logger.warning("Could not upload thumbnail for %s", key, exc_info=True)
    return prefix() + key


def _hex_key_for(url):
    # Only read objects that this storage backend could have written.
    origin = prefix()
    key = url.removeprefix(origin)
    if key == url or len(key) != 32 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("Unknown original")
    return key


def key_for(url):
    return "originals/" + _hex_key_for(url)


def thumbnail_key_for(url):
    return "thumbnails/" + _hex_key_for(url)


def _is_not_found(error: ClientError) -> bool:
    code = str(error.response.get("Error", {}).get("Code", ""))
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return status == 404 or code in {"NoSuchKey", "404", "NotFound"}


def delete(url):
    hex_key = _hex_key_for(url)
    s3 = client()
    s3.delete_object(Bucket=settings.PATCH_S3_BUCKET, Key="originals/" + hex_key)
    try:
        s3.delete_object(Bucket=settings.PATCH_S3_BUCKET, Key="thumbnails/" + hex_key)
    except ClientError as error:
        if not _is_not_found(error):
            raise


def open_original(url):
    key = key_for(url)
    return client().get_object(Bucket=settings.PATCH_S3_BUCKET, Key=key)


def open_thumbnail(url):
    key = thumbnail_key_for(url)
    try:
        return client().get_object(Bucket=settings.PATCH_S3_BUCKET, Key=key)
    except ClientError as error:
        if _is_not_found(error):
            return open_original(url)
        raise
