"""Private, path-style S3 storage for registry originals."""
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import boto3
from botocore.config import Config
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


def endpoint():
    url = settings.PATCH_S3_ENDPOINT.rstrip("/")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.path or parts.username or parts.query or parts.fragment:
        raise ImproperlyConfigured("PATCH_S3_ENDPOINT requires an HTTPS origin")
    return url


def client():
    secret = settings.PATCH_S3_SECRET
    if settings.PATCH_S3_SECRET_FILE:
        secret = Path(settings.PATCH_S3_SECRET_FILE).read_text().strip()
    return boto3.client(
        "s3", endpoint_url=endpoint(), verify=settings.PATCH_S3_CA,
        region_name=settings.PATCH_S3_REGION, aws_access_key_id=settings.PATCH_S3_KEY,
        aws_secret_access_key=secret,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 2}),
    )


def prefix():
    return f"{endpoint()}/{settings.PATCH_S3_BUCKET}/originals/"


def save(upload):
    key = uuid4().hex
    upload.seek(0)
    client().put_object(Bucket=settings.PATCH_S3_BUCKET, Key=f"originals/{key}",
                        Body=upload, ContentType=upload.content_type)
    return prefix() + key


def key_for(url):
    # Only read objects that this storage backend could have written.
    origin = prefix()
    key = url.removeprefix(origin)
    if key == url or len(key) != 32 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("Unknown original")
    return "originals/" + key


def delete(url):
    client().delete_object(Bucket=settings.PATCH_S3_BUCKET, Key=key_for(url))


def open_original(url):
    key = key_for(url)
    return client().get_object(Bucket=settings.PATCH_S3_BUCKET, Key=key)
