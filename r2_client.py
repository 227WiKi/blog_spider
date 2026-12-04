"""S3-compatible object operations for Backblaze B2 and Cloudflare R2."""
from __future__ import annotations

import base64
import hashlib
import hmac
import mimetypes
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit

import requests
from tqdm import tqdm

from blog_resource_urls import storage_backend_from_env
from image_utils import TRANSIENT_STATUSES, content_length, validate_image_bytes

DEFAULT_B2_ENDPOINT = "https://s3.us-east-005.backblazeb2.com"
DEFAULT_B2_REGION = "us-east-005"
DEFAULT_R2_REGION = "auto"
DEFAULT_B2_CACHE_CONTROL = "public, max-age=31536000, immutable"

_B2_ENDPOINT_REGION_RE = re.compile(r"^s3\.([a-z0-9-]+)\.backblazeb2\.com$")


def _env_str(name):
    value = (os.getenv(name) or "").strip()
    return value or None


def _endpoint_hostname(endpoint):
    if not endpoint:
        return ""
    try:
        return (urlsplit(endpoint).hostname or "").lower()
    except ValueError:
        return ""


def _is_b2_endpoint(endpoint):
    hostname = _endpoint_hostname(endpoint)
    return hostname == "backblazeb2.com" or hostname.endswith(".backblazeb2.com")


def _infer_b2_region(endpoint):
    match = _B2_ENDPOINT_REGION_RE.match(_endpoint_hostname(endpoint))
    return match.group(1) if match else None


@dataclass(frozen=True)
class R2ObjectInfo:
    exists: bool
    object_key: str
    status_code: Optional[int] = None
    content_length: Optional[int] = None
    content_type: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    attempts: int = 0
    is_transient_error: bool = False
    error: Optional[str] = None


@dataclass(frozen=True)
class R2ObjectData(R2ObjectInfo):
    data: Optional[bytes] = None


@dataclass(frozen=True)
class R2UploadResult:
    ok: bool
    object_key: str
    status_code: Optional[int] = None
    etag: Optional[str] = None
    size: int = 0
    md5: str = ""
    content_type: Optional[str] = None
    attempts: int = 0
    is_transient_error: bool = False
    error: Optional[str] = None
    precondition_failed: bool = False


class R2Client:
    supports_conditional_writes = True

    def __init__(self, max_retries=3, retry_backoff=1.0):
        if max_retries < 1:
            raise ValueError("max_retries must be positive")
        raw_backend = (os.getenv("STORAGE_BACKEND") or "").strip().lower()
        if raw_backend not in {"", "b2", "r2"}:
            self._invalid_backend = raw_backend
            self.backend = "r2"
        else:
            self._invalid_backend = None
            self.backend = storage_backend_from_env() or "r2"

        if self.backend == "b2":
            self.account_id = None
            self.access_key_id = _env_str("B2_ACCESS_KEY_ID")
            self.secret_access_key = _env_str("B2_SECRET_ACCESS_KEY")
            self.bucket_name = _env_str("B2_BUCKET_NAME")
            self.endpoint = _env_str("B2_ENDPOINT")
            self._explicit_region = _env_str("B2_REGION")
            self.root_folder_path = os.environ["B2_PREFIX"].strip("/") if "B2_PREFIX" in os.environ else ""
            if not self.endpoint and self.access_key_id and self.secret_access_key:
                self.endpoint = DEFAULT_B2_ENDPOINT
        else:
            self.account_id = _env_str("R2_ACCOUNT_ID")
            self.access_key_id = _env_str("R2_ACCESS_KEY_ID")
            self.secret_access_key = _env_str("R2_SECRET_ACCESS_KEY")
            self.bucket_name = _env_str("R2_BUCKET_NAME")
            self.endpoint = _env_str("R2_ENDPOINT")
            self._explicit_region = _env_str("R2_REGION")
            self.root_folder_path = (
                os.environ["R2_BLOG_PREFIX"].strip("/") if "R2_BLOG_PREFIX" in os.environ else "archive/blog"
            )

        self._has_explicit_cache_control = "BLOG_UPLOAD_CACHE_CONTROL" in os.environ
        self._explicit_cache_control = (os.environ.get("BLOG_UPLOAD_CACHE_CONTROL") or "").strip() or None
        self.session = requests.Session()
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self._synced_endpoint = None
        self._sync_endpoint_defaults()

    @property
    def backend_label(self):
        return "Backblaze B2" if (self.backend == "b2" or _is_b2_endpoint(self.endpoint)) else "R2"

    def _sync_endpoint_defaults(self):
        is_b2 = _is_b2_endpoint(self.endpoint)
        inferred_region = _infer_b2_region(self.endpoint)
        if self._explicit_region:
            self.region = self._explicit_region
        elif inferred_region:
            self.region = inferred_region
        elif self.backend == "b2":
            self.region = DEFAULT_B2_REGION
        else:
            self.region = DEFAULT_R2_REGION
        self.supports_conditional_writes = not is_b2
        if self._has_explicit_cache_control:
            self.upload_cache_control = self._explicit_cache_control
        else:
            self.upload_cache_control = DEFAULT_B2_CACHE_CONTROL if (self.backend == "b2" or is_b2) else None
        self._synced_endpoint = self.endpoint

    def connect(self):
        if self._invalid_backend:
            tqdm.write(f"[ERROR] Unsupported STORAGE_BACKEND: {self._invalid_backend!r}. Expected 'b2' or 'r2'.")
            return False
        if self.backend == "b2":
            if not self.endpoint and self.access_key_id and self.secret_access_key:
                self.endpoint = DEFAULT_B2_ENDPOINT
            if not all((self.endpoint, self.access_key_id, self.secret_access_key, self.bucket_name)):
                tqdm.write("[ERROR] Set B2_ACCESS_KEY_ID, B2_SECRET_ACCESS_KEY, B2_BUCKET_NAME (and optionally B2_ENDPOINT).")
                return False
        else:
            if not self.endpoint and self.account_id:
                self.endpoint = f"https://{self.account_id}.r2.cloudflarestorage.com"
            if not all((self.endpoint, self.access_key_id, self.secret_access_key, self.bucket_name)):
                tqdm.write("[ERROR] Set R2_ACCOUNT_ID (or R2_ENDPOINT), R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_BUCKET_NAME.")
                return False
        try:
            parsed = urlsplit(self.endpoint)
            valid = (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                     and not parsed.path.rstrip("/") and not parsed.query and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            endpoint_var = "B2_ENDPOINT" if self.backend == "b2" else "R2_ENDPOINT"
            tqdm.write(f"[ERROR] {endpoint_var} must be an HTTPS origin without a path.")
            return False
        self.endpoint = self.endpoint.rstrip("/")
        if self.endpoint != self._synced_endpoint:
            self._sync_endpoint_defaults()
        return True

    @staticmethod
    def _sign(key, message):
        return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

    def _authorization_headers(self, method, canonical_uri, payload_hash, now, extra_signed_headers=None):
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        region = self.region or DEFAULT_R2_REGION
        headers = {"x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
        headers.update(extra_signed_headers or {})
        canonical = {name.lower(): " ".join(value.split()) for name, value in headers.items()}
        canonical["host"] = urlsplit(self.endpoint).netloc
        names = sorted(canonical)
        signed_headers = ";".join(names)
        canonical_headers = "".join(f"{name}:{canonical[name]}\n" for name in names)
        canonical_request = "\n".join(
            [method, canonical_uri, "", canonical_headers, signed_headers, payload_hash]
        )
        scope = f"{date_stamp}/{region}/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256", amz_date, scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ])
        key = ("AWS4" + self.secret_access_key).encode("utf-8")
        for part in (date_stamp, region, "s3", "aws4_request"):
            key = self._sign(key, part)
        signature = self._sign(key, string_to_sign).hex()
        headers["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return headers

    def build_object_key(self, remote_subfolder, filename):
        return "/".join(
            part.strip("/")
            for part in (self.root_folder_path or "", remote_subfolder or "", filename or "")
            if part.strip("/")
        )

    def canonical_uri_for_key(self, object_key):
        return "/" + quote(f"{self.bucket_name}/{object_key}", safe="/-_.~")

    def _request(self, method, uri, payload=b"", signed_headers=None):
        payload_hash = hashlib.sha256(payload).hexdigest()
        for attempt in range(1, self.max_retries + 1):
            headers = self._authorization_headers(method, uri, payload_hash, datetime.now(timezone.utc), signed_headers)
            options = {"headers": headers, "timeout": 60 if method == "PUT" else 30, "allow_redirects": False}
            if method == "PUT":
                options["data"] = payload
            response = None
            try:
                response = getattr(self.session, method.lower())(f"{self.endpoint}{uri}", **options)
                if method == "GET" and response.status_code == 200:
                    expected = content_length(response.headers)
                    if expected is not None and expected != len(response.content):
                        raise requests.exceptions.ChunkedEncodingError("Incomplete R2 response")
                if response.status_code not in TRANSIENT_STATUSES:
                    return response, attempt, None
                error = f"R2 HTTP {response.status_code}"
            except requests.RequestException as exc:
                error = type(exc).__name__ + ": " + str(exc)
            if attempt == self.max_retries:
                return response, attempt, error
            time.sleep(self.retry_backoff * attempt)

    def check_bucket_access(self):
        """Validate credentials and bucket access without changing any objects."""
        if not self.connect():
            return False
        uri = "/" + quote(self.bucket_name, safe="-_.~")
        response, _, error = self._request("HEAD", uri)
        if response is not None and response.status_code == 200:
            return True
        if error is None:
            error = f"HTTP {response.status_code}"
        tqdm.write(f"[ERROR] {self.backend_label} HeadBucket failed: {error}")
        return False

    def _read_object(self, method, object_key):
        details = {"object_key": object_key, "exists": False}
        if not self.connect():
            return dict(details, error="R2 configuration is invalid")
        response, attempts, error = self._request(method, self.canonical_uri_for_key(object_key))
        status = response.status_code if response is not None else None
        details.update(status_code=status, attempts=attempts)
        if error:
            return dict(details, error=error, is_transient_error=True)
        if status != 200:
            return dict(details, error="auth/forbidden" if status in {401, 403} else f"R2 HTTP {status}")
        details.update(
            exists=True, content_length=content_length(response.headers),
            content_type=response.headers.get("Content-Type"),
            etag=response.headers.get("ETag"), last_modified=response.headers.get("Last-Modified"),
        )
        if method == "GET":
            details["data"] = response.content
        return details

    def head_object(self, object_key):
        return R2ObjectInfo(**self._read_object("HEAD", object_key))

    def get_object(self, object_key):
        return R2ObjectData(**self._read_object("GET", object_key))

    def put_object(self, object_key, content, *, content_type=None, validate_image=True,
                   filename=None, verify_head=False, if_none_match=None, if_match=None,
                   cache_control=None):
        if not self.connect():
            return R2UploadResult(False, object_key, error="R2 configuration is invalid")
        if not content:
            return R2UploadResult(False, object_key, error="Empty upload")
        if if_none_match is not None and if_match is not None:
            return R2UploadResult(False, object_key, error="Supply one write condition")
        if validate_image:
            validation = validate_image_bytes(content, filename)
            if not validation.valid:
                return R2UploadResult(False, object_key, error=validation.error)
            content_type = validation.mime_type
        content_type = content_type or mimetypes.guess_type(filename or object_key)[0] or "application/octet-stream"
        md5 = hashlib.md5(content)
        headers = {"Content-MD5": base64.b64encode(md5.digest()).decode("ascii"), "Content-Type": content_type}
        effective_cache_control = self.upload_cache_control if cache_control is None else cache_control
        if effective_cache_control:
            headers["Cache-Control"] = effective_cache_control
        if if_none_match is not None:
            headers["If-None-Match"] = if_none_match
        if if_match is not None:
            headers["If-Match"] = if_match if if_match == "*" or if_match.startswith('"') else f'"{if_match}"'
        response, attempts, error = self._request("PUT", self.canonical_uri_for_key(object_key), content, headers)
        status = response.status_code if response is not None else None
        etag = response.headers.get("ETag") if status in {200, 201} else None
        details = dict(object_key=object_key, status_code=status, etag=etag, size=len(content),
                       md5=md5.hexdigest(), content_type=content_type, attempts=attempts)
        if error or status not in {200, 201}:
            return R2UploadResult(False, error=error or f"R2 PutObject HTTP {status}",
                                  is_transient_error=error is not None, precondition_failed=status == 412, **details)
        digest = (etag or "").strip('"').lower()
        if re.fullmatch(r"[0-9a-f]{32}", digest) and digest != md5.hexdigest():
            return R2UploadResult(False, error="Uploaded ETag does not match Content-MD5", **details)
        if verify_head:
            observed = self.head_object(object_key)
            if (not observed.exists or observed.content_length != len(content)
                    or (etag is not None and etag != observed.etag)):
                return R2UploadResult(False, error="R2 verification failed: " + (observed.error or "unexpected size or ETag"),
                                      is_transient_error=observed.is_transient_error, **details)
        return R2UploadResult(True, **details)

    def upload_file_result(self, local_path, remote_subfolder, *, validate_image=True, verify_head=False,
                           cache_control=None):
        path = Path(local_path)
        key = self.build_object_key(remote_subfolder, path.name)
        try:
            content = path.read_bytes()
        except OSError as error:
            return R2UploadResult(False, key, error=str(error))
        return self.put_object(key, content, validate_image=validate_image, filename=path.name,
                               verify_head=verify_head, cache_control=cache_control)

    def upload_file(self, local_path, remote_subfolder, *, validate_image=True, verify_head=False,
                    cache_control=None):
        result = self.upload_file_result(local_path, remote_subfolder, validate_image=validate_image,
                                         verify_head=verify_head, cache_control=cache_control)
        if not result.ok:
            tqdm.write(f"[ERROR] {result.object_key}: {result.error}")
        return result.ok
