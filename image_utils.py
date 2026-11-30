"""Image decoding and bounded HTTP retries shared by the scraper and audit tools."""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Optional

import requests
from PIL import Image, ImageFile, ImageSequence

from blog_resource_urls import source_filename

TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
FORMAT_TO_MIME = {
    "JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp",
    "BMP": "image/bmp", "TIFF": "image/tiff", "AVIF": "image/avif",
}
ImageFile.LOAD_TRUNCATED_IMAGES = False


@dataclass(frozen=True)
class ImageValidationResult:
    valid: bool
    format: Optional[str] = None
    mime_type: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    size: int = 0
    md5: str = ""
    sha256: str = ""
    error: Optional[str] = None


@dataclass(frozen=True)
class ImageDownloadResult:
    ok: bool
    data: Optional[bytes] = None
    validation: Optional[ImageValidationResult] = None
    status_code: Optional[int] = None
    content_type: Optional[str] = None
    attempts: int = 1
    is_transient_error: bool = False
    error: Optional[str] = None


def validate_image_bytes(data: bytes, filename: Optional[str] = None) -> ImageValidationResult:
    hashes = {
        "size": len(data), "md5": hashlib.md5(data).hexdigest(),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if not data or data[:512].lstrip().lower().startswith((b"<!doctype", b"<html", b"<?xml", b"<svg", b"{")):
        return ImageValidationResult(False, error="Empty response or non-image document", **hashes)
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
        with Image.open(BytesIO(data)) as image:
            fmt = image.format
            width, height = image.size
            if fmt not in FORMAT_TO_MIME or width <= 0 or height <= 0:
                raise ValueError("Unsupported image format or dimensions")
            for frame in ImageSequence.Iterator(image):
                frame.load()
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as error:
        return ImageValidationResult(False, error=f"Image decode failed: {error}", **hashes)
    return ImageValidationResult(True, fmt, FORMAT_TO_MIME[fmt], width, height, **hashes)


def validate_image_file(path) -> ImageValidationResult:
    path = Path(path)
    try:
        return validate_image_bytes(path.read_bytes(), path.name)
    except OSError as error:
        return ImageValidationResult(False, error=str(error))


def content_length(headers):
    value = headers.get("Content-Length")
    return int(value) if isinstance(value, str) and value.isascii() and value.isdecimal() else None


def download_and_validate_image(session, url, *, timeout=20, max_retries=3, retry_backoff=1.5):
    for attempt in range(1, max_retries + 1):
        status = None
        try:
            with session.get(url, stream=True, timeout=timeout) as response:
                status = response.status_code
                mime = response.headers.get("Content-Type")
                if status != 200:
                    result = ImageDownloadResult(
                        False, status_code=status, content_type=mime, attempts=attempt,
                        is_transient_error=status in TRANSIENT_STATUSES, error=f"HTTP {status}",
                    )
                else:
                    data = b"".join(response.iter_content(64 * 1024))
                    expected = content_length(response.headers)
                    encoding = response.headers.get("Content-Encoding", "identity").lower()
                    if encoding == "identity" and expected is not None and expected != len(data):
                        raise requests.exceptions.ChunkedEncodingError("Incomplete image response")
                    validation = validate_image_bytes(data, source_filename(url))
                    return ImageDownloadResult(
                        validation.valid, data if validation.valid else None, validation,
                        status, mime, attempt, error=validation.error,
                    )
        except requests.RequestException as error:
            result = ImageDownloadResult(
                False, status_code=status, attempts=attempt, is_transient_error=True,
                error=type(error).__name__ + ": " + str(error),
            )
        if not result.is_transient_error or attempt == max_retries:
            return result
        time.sleep(retry_backoff * attempt)
    raise ValueError("max_retries must be positive")
