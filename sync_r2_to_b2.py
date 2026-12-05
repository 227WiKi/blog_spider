#!/usr/bin/env python3
"""Copy blog objects from Cloudflare R2 to Backblaze B2 using their S3 APIs."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import requests
from dotenv import load_dotenv
from requests.packages.urllib3.exceptions import HTTPError as TransportError
from tqdm import tqdm


B2_DEFAULT_REGION = "us-east-005"
B2_DEFAULT_ENDPOINT = f"https://s3.{B2_DEFAULT_REGION}.backblazeb2.com"
TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504}
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class MigrationError(Exception):
    """An S3 operation, object comparison, or transfer failed."""


@dataclass(frozen=True)
class Bucket:
    label: str
    endpoint: str
    region: str
    name: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: int
    etag: str


def normalize_etag(etag: str | None) -> str:
    return (etag or "").strip().strip('"').lower()


def is_md5(etag: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{32}", etag) is not None


def infer_b2_region(endpoint: str) -> str:
    hostname = urlsplit(endpoint).hostname or ""
    match = re.fullmatch(r"s3\.([a-z0-9-]+)\.backblazeb2\.com", hostname)
    return match[1] if match else B2_DEFAULT_REGION


def canonical_query(params: dict[str, str]) -> str:
    encoded = [(quote(name, safe=""), quote(value, safe="")) for name, value in params.items()]
    return "&".join(f"{name}={value}" for name, value in sorted(encoded))


def sign_request(bucket, method, uri, query, payload_hash, now, extra_headers=None):
    timestamp = now.strftime("%Y%m%dT%H%M%SZ")
    date = now.strftime("%Y%m%d")
    headers = {
        "Host": urlsplit(bucket.endpoint).netloc,
        "x-amz-date": timestamp,
        "x-amz-content-sha256": payload_hash,
        **(extra_headers or {}),
    }
    canonical = {name.lower(): " ".join(value.split()) for name, value in headers.items()}
    signed_names = ";".join(sorted(canonical))
    signed_values = "".join(f"{name}:{canonical[name]}\n" for name in sorted(canonical))
    request = "\n".join((method, uri, query, signed_values, signed_names, payload_hash))
    scope = f"{date}/{bucket.region}/s3/aws4_request"
    to_sign = "\n".join((
        "AWS4-HMAC-SHA256", timestamp, scope, hashlib.sha256(request.encode()).hexdigest(),
    ))
    signing_key = ("AWS4" + bucket.secret_key).encode()
    for part in (date, bucket.region, "s3", "aws4_request"):
        signing_key = hmac.digest(signing_key, part.encode(), "sha256")
    signature = hmac.digest(signing_key, to_sign.encode(), "sha256").hex()
    headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={bucket.access_key}/{scope}, "
        f"SignedHeaders={signed_names}, Signature={signature}"
    )
    return headers


class S3Client:
    def __init__(self, bucket, *, read_only=False, max_retries=3, retry_backoff=1.0):
        self.bucket = bucket
        self.read_only = read_only
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff
        self._local = threading.local()
        self._sessions = ExitStack()
        self._session_lock = threading.Lock()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._sessions.close()

    def _session(self):
        if not hasattr(self._local, "session"):
            session = requests.Session()
            with self._session_lock:
                self._sessions.callback(session.close)
            self._local.session = session
        return self._local.session

    def _request(self, operation, method, *, key=None, params=None, data=None, extra_headers=None):
        if self.read_only and method not in {"GET", "HEAD"}:
            raise MigrationError(f"{self.bucket.label} is read-only")
        uri = "/" + quote(self.bucket.name, safe="")
        if key is not None:
            uri += "/" + quote(key, safe="/")
        query = canonical_query(params or {})
        url = f"{self.bucket.endpoint}{uri}" + (f"?{query}" if query else "")
        payload_hash = EMPTY_SHA256 if data is None else hashlib.sha256(data).hexdigest()
        download = operation == "GetObject"
        success_statuses = {200, 201, 204} if method == "PUT" else {200}
        session = self._session()
        for attempt in range(self.max_retries + 1):
            headers = sign_request(
                self.bucket, method, uri, query, payload_hash, datetime.now(timezone.utc), extra_headers,
            )
            try:
                request = session.prepare_request(requests.Request(method, url, data=data))
                # requests can normalize dot segments during preparation. S3 signs the literal key.
                request.url = url
                request.headers.update(headers)
                options = session.merge_environment_settings(url, {}, download, None, None)
                with session.send(request, timeout=60, allow_redirects=False, **options) as response:
                    status = response.status_code
                    if status in success_statuses:
                        # Keep the stored bytes even when Content-Encoding is set on the object.
                        body = response.raw.read(decode_content=False) if download else response.content
                        return response.headers, body
                    failure = f"HTTP {status}"
                    if status not in TRANSIENT_STATUSES:
                        raise MigrationError(f"{self.bucket.label} {operation}: {failure}")
            except (requests.RequestException, TransportError) as exc:
                failure = type(exc).__name__
            if attempt < self.max_retries:
                time.sleep(self.retry_backoff * 2**attempt)
        raise MigrationError(f"{self.bucket.label} {operation}: {failure} after {attempt + 1} attempts")

    def head_bucket(self):
        self._request("HeadBucket", "HEAD")

    def list_objects(self, prefix):
        params = {"list-type": "2", "encoding-type": "url", "prefix": prefix}
        seen_tokens = set()
        seen_keys = set()
        while True:
            _, payload = self._request("ListObjectsV2", "GET", params=params)
            try:
                root = ET.fromstring(payload)
                if root.tag.rsplit("}", 1)[-1] != "ListBucketResult":
                    raise ValueError("unexpected root element")
                truncated = root.findtext("{*}IsTruncated")
                if truncated not in {"true", "false"}:
                    raise ValueError("invalid IsTruncated")
                encoded = root.findtext("{*}EncodingType") == "url"
                for item in root.findall("{*}Contents"):
                    key = item.findtext("{*}Key", "")
                    if encoded:
                        key = unquote(key, errors="strict")
                    size_text = item.findtext("{*}Size", "")
                    if not re.fullmatch(r"[0-9]+", size_text) or len(size_text) > 20:
                        raise ValueError("invalid object size")
                    if not key or not key.startswith(prefix) or key in seen_keys:
                        raise ValueError("invalid or duplicate object")
                    seen_keys.add(key)
                    yield ObjectInfo(key, int(size_text), normalize_etag(item.findtext("{*}ETag")))
                if truncated == "false":
                    return
                token = root.findtext("{*}NextContinuationToken")
                if not token or token in seen_tokens:
                    raise ValueError("missing or repeated continuation token")
                seen_tokens.add(token)
                # Continuation tokens are opaque even when the object keys are URL-encoded.
                params["continuation-token"] = token
            except (ET.ParseError, ValueError) as exc:
                raise MigrationError(f"{self.bucket.label} ListObjectsV2: invalid listing ({exc})") from None

    def get_object(self, obj):
        # Disable transport compression so the raw response matches the stored object.
        headers, body = self._request(
            "GetObject", "GET", key=obj.key, extra_headers={"Accept-Encoding": "identity"},
        )
        length = headers.get("Content-Length")
        if length is not None:
            try:
                length = int(length)
            except ValueError:
                raise MigrationError("Invalid download Content-Length") from None
            if length != len(body):
                raise MigrationError("Download Content-Length does not match the downloaded bytes")
        if obj.size != len(body):
            raise MigrationError("Download size does not match the source listing")
        digest = hashlib.md5(body)
        for etag in (obj.etag, normalize_etag(headers.get("ETag"))):
            if is_md5(etag) and etag != digest.hexdigest():
                raise MigrationError("Downloaded MD5 does not match the source ETag")
        return headers, body, digest

    def put_object(self, key, body, digest, headers, cache_control):
        content_type = headers.get("Content-Type") or mimetypes.guess_type(key)[0]
        upload_headers = {
            "Content-Type": content_type or "application/octet-stream",
            "Content-MD5": base64.b64encode(digest.digest()).decode("ascii"),
        }
        if headers.get("Content-Encoding"):
            upload_headers["Content-Encoding"] = headers["Content-Encoding"]
        if cache_control is not None:
            upload_headers["Cache-Control"] = cache_control
        returned, _ = self._request("PutObject", "PUT", key=key, data=body, extra_headers=upload_headers)
        etag = normalize_etag(returned.get("ETag"))
        if is_md5(etag) and etag != digest.hexdigest():
            raise MigrationError("Upload response ETag does not match the uploaded MD5")
        return etag


def compare(source: ObjectInfo, destination: ObjectInfo | None) -> str | None:
    if destination is None:
        return "missing"
    if source.size != destination.size:
        return "size_mismatch"
    if "-" in source.etag or "-" in destination.etag:
        return None
    if not is_md5(source.etag) or not is_md5(destination.etag):
        return "md5_unavailable"
    return None if source.etag == destination.etag else "etag_mismatch"


@dataclass(frozen=True)
class Mapping:
    source: ObjectInfo
    dest_key: str
    dest: ObjectInfo | None
    difference: str | None

    @property
    def multipart(self):
        return "-" in self.source.etag or (self.dest is not None and "-" in self.dest.etag)

    def details(self, status):
        return {
            "source_key": self.source.key,
            "destination_key": self.dest_key,
            "size": self.source.size,
            "source_etag": self.source.etag,
            "destination_size": self.dest.size if self.dest else None,
            "destination_etag": self.dest.etag if self.dest else None,
            "difference": self.difference,
            "status": status,
        }


def transfer(item, source, dest, cache_control):
    try:
        headers, body, digest = source.get_object(item.source)
        etag = dest.put_object(item.dest_key, body, digest, headers, cache_control)
    except MigrationError as exc:
        return {**item.details("failed"), "error": str(exc)}
    return {**item.details("transferred"), "uploaded_etag": etag}


def directory_prefix(path):
    path = path.strip("/")
    return path + "/" if path else ""


def run(args, source, dest, report):
    source_prefix = directory_prefix(args.source_prefix)
    dest_prefix = directory_prefix(args.dest_prefix)
    subprefix = directory_prefix(args.subprefix)
    source_objects = list(source.list_objects(source_prefix + subprefix))
    dest_objects = list(dest.list_objects(dest_prefix + subprefix))
    dest_by_key = {obj.key: obj for obj in dest_objects if not obj.key.endswith("/")}
    mappings = []
    for obj in source_objects:
        if obj.key.endswith("/"):
            continue
        dest_key = dest_prefix + obj.key[len(source_prefix):]
        matching = dest_by_key.pop(dest_key, None)
        mappings.append(Mapping(obj, dest_key, matching, compare(obj, matching)))

    discrepancies = [item for item in mappings if item.difference]
    if args.verify:
        pending = discrepancies
    else:
        pending = [
            item for item in mappings
            if item.difference or args.force or (args.reupload_multipart and item.multipart)
        ]
    planned = [] if args.verify else pending[:args.limit]
    summary = {
        "source_count": len(mappings),
        "source_bytes": sum(item.source.size for item in mappings),
        "destination_count": sum(not obj.key.endswith("/") for obj in dest_objects),
        "source_placeholders": len(source_objects) - len(mappings),
        "destination_placeholders": sum(obj.key.endswith("/") for obj in dest_objects),
        "already_synced": len(mappings) - len(pending),
        "missing": sum(item.difference == "missing" for item in discrepancies),
        "mismatched": sum(item.difference != "missing" for item in discrepancies),
        "unexpected_destination": len(dest_by_key),
        "to_transfer": len(planned),
        "bytes_to_transfer": sum(item.source.size for item in planned),
        "deferred": 0 if args.verify else len(pending) - len(planned),
        "transferred": 0,
        "bytes_transferred": 0,
        "failed": 0,
    }
    report["summary"] = summary
    print(f"Source: {summary['source_count']} objects, {summary['source_bytes']} bytes")
    print(f"Destination: {summary['destination_count']} objects")
    print(f"Ignored directory placeholders: {summary['source_placeholders']} source, "
          f"{summary['destination_placeholders']} destination")
    print(f"Already synced: {summary['already_synced']}")
    print(f"Missing: {summary['missing']}, mismatched: {summary['mismatched']}, "
          f"destination-only: {summary['unexpected_destination']}")
    results = {item.dest_key: item.details(
        "missing" if item.difference == "missing" else "mismatched",
    ) for item in discrepancies}
    for key, obj in dest_by_key.items():
        results[key] = {"destination_key": key, "size": obj.size, "destination_etag": obj.etag,
                        "status": "unexpected_destination"}
    if args.verify:
        for result in list(results.values())[:5]:
            key = json.dumps(result["destination_key"], ensure_ascii=False)
            print(f"  {key}: {result.get('difference', result['status'])}")
    else:
        print(f"To transfer: {summary['to_transfer']} objects, {summary['bytes_to_transfer']} bytes")
        if summary["deferred"]:
            print(f"Deferred by --limit: {summary['deferred']}")
        if args.dry_run:
            print("Sample key mappings:")
            for item in (planned or mappings)[:5]:
                source_key = json.dumps(item.source.key, ensure_ascii=False)
                dest_key = json.dumps(item.dest_key, ensure_ascii=False)
                print(f"  {source_key} -> {dest_key}")
        elif planned:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                try:
                    futures = [pool.submit(transfer, item, source, dest, args.cache_control) for item in planned]
                    for future in tqdm(as_completed(futures), total=len(planned), unit="object", disable=None):
                        result = future.result()
                        results[result["destination_key"]] = result
                        if result["status"] == "transferred":
                            summary["transferred"] += 1
                            summary["bytes_transferred"] += result["size"]
                        else:
                            summary["failed"] += 1
                            key = json.dumps(result["source_key"], ensure_ascii=False)
                            tqdm.write(f"Failed {key}: {result['error']}", file=sys.stderr)
                except KeyboardInterrupt:
                    pool.shutdown(cancel_futures=True)
                    raise
                finally:
                    report["objects"] = list(results.values())
        if not args.dry_run:
            print(f"Transferred: {summary['transferred']} objects, {summary['bytes_transferred']} bytes, "
                  f"failed: {summary['failed']}")
    report["objects"] = list(results.values())
    if args.verify:
        return int(bool(discrepancies or dest_by_key))
    return int(summary["failed"] > 0)


def get_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="List and plan without uploading")
    mode.add_argument("--verify", action="store_true",
                      help="Check both prefixes for missing, mismatched, or destination-only objects")
    for service in ("r2", "b2"):
        for name in ("endpoint", "region", "bucket-name", "access-key-id", "secret-access-key"):
            parser.add_argument(f"--{service}-{name}")
    parser.add_argument("--r2-account-id")
    parser.add_argument("--source-prefix", default=os.getenv("R2_BLOG_PREFIX", "archive/blog"))
    parser.add_argument("--dest-prefix", default=os.getenv("B2_PREFIX", ""))
    parser.add_argument("--subprefix", default="", help="Directory under the source prefix, such as mao/")
    parser.add_argument("--limit", type=int, help="Maximum number of objects to transfer")
    parser.add_argument("--force", action="store_true", help="Transfer even when the destination matches")
    parser.add_argument("--reupload-multipart", action="store_true", help="Transfer objects with multipart ETags")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--cache-control")
    parser.add_argument("--max-retries", type=int, default=3, help="Additional attempts per transient request failure")
    parser.add_argument("--retry-backoff", type=float, default=1.0, help="Initial retry delay in seconds")
    parser.add_argument("--report", type=Path, help="Write a JSON report to this path")
    return parser


def bucket_config(args, service, default_endpoint=None):
    def setting(name):
        return getattr(args, f"{service}_{name}") or os.getenv(f"{service.upper()}_{name.upper()}")

    label = service.upper()
    endpoint = setting("endpoint") or default_endpoint
    name = setting("bucket_name")
    access_key = setting("access_key_id")
    secret_key = setting("secret_access_key")
    if not all((endpoint, name, access_key, secret_key)):
        raise ValueError(f"Set {label}_ENDPOINT, {label}_BUCKET_NAME, {label}_ACCESS_KEY_ID and "
                         f"{label}_SECRET_ACCESS_KEY" + (" (R2_ACCOUNT_ID can derive the endpoint)" if service == "r2" else ""))
    try:
        parsed = urlsplit(endpoint)
        valid = (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                 and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment)
        parsed.port
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{label}_ENDPOINT must be an HTTPS origin")
    if "/" in name or name in {".", ".."}:
        raise ValueError(f"{label}_BUCKET_NAME must be a bucket name")
    default_region = "auto" if service == "r2" else infer_b2_region(endpoint)
    return Bucket(label, f"https://{parsed.netloc.lower()}", setting("region") or default_region, name, access_key, secret_key)


def main(argv=None):
    load_dotenv()
    parser = get_parser()
    args = parser.parse_args(argv)
    if args.workers < 1 or args.max_retries < 0 or (args.limit is not None and args.limit < 0):
        parser.error("--workers must be positive and --limit and --max-retries must be non-negative")
    if not math.isfinite(args.retry_backoff) or args.retry_backoff < 0:
        parser.error("--retry-backoff must be finite and non-negative")
    if args.cache_control is not None:
        try:
            args.cache_control.encode("latin-1")
            requests.utils.check_header_validity(("Cache-Control", args.cache_control))
        except (UnicodeEncodeError, requests.exceptions.InvalidHeader):
            parser.error("--cache-control must be a valid HTTP header value")
    account_id = args.r2_account_id or os.getenv("R2_ACCOUNT_ID")
    r2_default_endpoint = f"https://{account_id}.r2.cloudflarestorage.com" if account_id else None
    if args.r2_account_id and not args.r2_endpoint:
        args.r2_endpoint = r2_default_endpoint
    try:
        r2 = bucket_config(args, "r2", r2_default_endpoint)
        b2 = bucket_config(args, "b2", B2_DEFAULT_ENDPOINT)
    except ValueError as exc:
        parser.error(str(exc))
    read_only = args.dry_run or args.verify
    if not read_only:
        source_url, dest_url = urlsplit(r2.endpoint), urlsplit(b2.endpoint)
        dest_host = dest_url.hostname.rstrip(".")
        same_origin = (source_url.hostname.rstrip("."), source_url.port or 443) == (dest_host, dest_url.port or 443)
        if dest_host.endswith(".r2.cloudflarestorage.com") or (same_origin and r2.name == b2.name):
            parser.error("The configured destination would write to R2")

    settings = ("dry_run", "verify", "force", "reupload_multipart", "limit", "workers",
                "max_retries", "retry_backoff", "cache_control")
    report = {"config": {
        **{name: getattr(args, name) for name in settings},
        "source": {"endpoint": r2.endpoint, "bucket": r2.name, "region": r2.region,
                   "prefix": directory_prefix(args.source_prefix)},
        "destination": {"endpoint": b2.endpoint, "bucket": b2.name, "region": b2.region,
                        "prefix": directory_prefix(args.dest_prefix)},
        "subprefix": directory_prefix(args.subprefix),
    }, "summary": {}, "objects": []}
    retry = {"max_retries": args.max_retries, "retry_backoff": args.retry_backoff}
    try:
        with S3Client(r2, read_only=True, **retry) as source, S3Client(b2, read_only=read_only, **retry) as dest:
            exit_code = run(args, source, dest, report)
    except KeyboardInterrupt:
        report["error"] = "Interrupted"
        print("Migration interrupted", file=sys.stderr)
        exit_code = 130
    except MigrationError as exc:
        report["error"] = str(exc)
        print(f"Migration failed: {exc}", file=sys.stderr)
        exit_code = 1
    if args.report is not None:
        try:
            args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"Could not write report: {exc}", file=sys.stderr)
            return 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
