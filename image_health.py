"""Local manual maintenance tool for reading blog images and reporting their health as JSON."""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from threading import local
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
import yaml
from dotenv import load_dotenv
from tqdm import tqdm

from blog_resource_urls import extract_legacy_blog_relative_path, parse_blog_resource_url, source_filename
from image_utils import download_and_validate_image, validate_image_bytes
from members import MEMBER_BY_ID, resolve_member
from post_contract import atomic_write, author_names, image_references, is_valid_date, read_frontmatter, split_frontmatter
from r2_client import R2Client

REPAIRABLE = {"r2_missing", "corrupted_image"}
HEXO_ORIGIN = "https://blog.227wiki.eu.org/"


@dataclass(frozen=True)
class ImageReference:
    post_id: str
    filepath: str
    author_raw: str
    author_en: str
    date: str
    title: str
    locations: list[str]


def _legacy_scalar(frontmatter, key):
    match = re.search(rf"^{key}:[ \t]*([^\r\n]*)", frontmatter, re.M)
    return match[1].strip() if match else ""


def read_post_metadata(frontmatter):
    try:
        data = read_frontmatter(frontmatter)
    except (ValueError, yaml.YAMLError):
        # Historical files include unquoted YAML scalars. A narrow fallback keeps their images visible to the audit.
        data = {key: _legacy_scalar(frontmatter, key) for key in ("title", "date", "author", "tags", "cover")}
    title = data.get("title")
    raw_title = _legacy_scalar(frontmatter, "title")
    if not isinstance(title, str) or (raw_title and not raw_title.startswith(('"', "'", "|", ">")) and " #" in raw_title):
        title = raw_title
    raw_date = data.get("date")
    day = raw_date.isoformat() if type(raw_date) is date else str(raw_date or "")
    names = list(author_names(data))
    matches = {member.id for name in names if (member := resolve_member(name))}
    author_en = next(iter(matches)) if len(matches) == 1 else ""
    return title, day, names[0] if names else "", author_en, data.get("cover")


def extract_post_image_references(path):
    path = Path(path)
    frontmatter, body = split_frontmatter(path.read_bytes().decode("utf-8"))
    title, date_value, raw_author, member, cover = read_post_metadata(frontmatter)
    locations = {}
    if isinstance(cover, str) and cover.strip():
        locations[cover.strip()] = {"cover"}
    for url, location in image_references(body):
        locations.setdefault(url, set()).add(location)
    return {
        url: ImageReference(path.stem, str(path), raw_author, member, date_value, title, sorted(found))
        for url, found in locations.items()
    }


def collect_references(paths, *, post_ids=(), member=None, status=None, date_from=None, date_to=None, limit=None):
    refs = {}
    errors = []
    scanned = 0
    for path in dict.fromkeys(Path(path).resolve() for path in paths):
        if post_ids and path.stem not in post_ids:
            continue
        try:
            extracted = extract_post_image_references(path)
            if extracted:
                first = next(iter(extracted.values()))
                day, author = first.date, first.author_en
            else:
                frontmatter, _ = split_frontmatter(path.read_bytes().decode("utf-8"))
                _, day, _, author, _ = read_post_metadata(frontmatter)
        except (OSError, UnicodeError, ValueError) as error:
            errors.append({"filepath": str(path), "error": str(error)})
            continue
        if member and author != member:
            continue
        if status and (author not in MEMBER_BY_ID or MEMBER_BY_ID[author].status != status):
            continue
        if (date_from or date_to) and not is_valid_date(day):
            continue
        if (date_from and day < date_from) or (date_to and day > date_to):
            continue
        scanned += 1
        for url, ref in extracted.items():
            refs.setdefault(url, []).append(ref)
        if limit is not None and scanned >= limit:
            break
    return refs, scanned, errors


def _public_check(session, url, timeout, retries, retry_backoff):
    result = download_and_validate_image(session, url, timeout=timeout, max_retries=retries, retry_backoff=retry_backoff)
    if result.ok:
        state = "public_ok"
    elif result.is_transient_error:
        state = "public_transient_error"
    elif result.status_code in {404, 410}:
        state = "public_missing"
    elif result.status_code == 200:
        state = "public_corrupted"
    else:
        state = "public_http_error"
    check = {
        "state": state, "status_code": result.status_code, "content_type": result.content_type,
        "attempts": result.attempts, "error": result.error,
        "validation": asdict(result.validation) if result.validation else None,
    }
    return check


def _r2_read_error(obj):
    if obj.is_transient_error:
        return "r2_transient_error"
    if obj.status_code == 404:
        return "r2_missing"
    if obj.status_code in {401, 403}:
        return "r2_auth_error"
    return "r2_error"


def check_r2_object(r2_client, parsed, public=None, force_r2_get=False):
    head = r2_client.head_object(parsed.object_key)
    check = {"state": "r2_error", "head": asdict(head)}
    if not head.exists:
        check["state"] = _r2_read_error(head)
        return check
    public_validation = public.get("validation") if public and public["state"] == "public_ok" else None
    if (not force_r2_get and public_validation and head.content_length == public_validation["size"]
            and (head.etag or "").strip('"').lower() == public_validation["md5"]):
        check.update(state="r2_ok", verification="matched_public_etag", validation=public_validation)
        return check
    obj = r2_client.get_object(parsed.object_key)
    check["get"] = {key: value for key, value in vars(obj).items() if key != "data"}
    if not obj.exists or obj.data is None:
        check["state"] = _r2_read_error(obj)
        return check
    validation = validate_image_bytes(obj.data, parsed.filename)
    check.update(state="r2_ok" if validation.valid else "r2_corrupted", verification="decoded_r2_bytes",
                 validation=asdict(validation))
    return check


def _diagnose(public, r2):
    r2_state, public_state = r2["state"], public["state"]
    if r2_state == "r2_missing":
        return "r2_missing"
    if r2_state == "r2_corrupted":
        return "corrupted_image"
    if r2_state in {"r2_error", "r2_auth_error"}:
        return r2_state
    if r2_state == "r2_transient_error" or public_state == "public_transient_error":
        return "transient_error"
    if public_state == "public_ok":
        return "healthy"
    if public_state in {"public_missing", "public_corrupted"} and r2_state == "r2_skipped":
        return public_state + "_r2_unchecked"
    return "cdn_error"


def check_image_resource(url, r2_client=None, *, session=None, timeout=20, retries=3,
                         retry_backoff=1.5, force_r2_get=False):
    if session is None:
        with requests.Session() as session:
            return check_image_resource(url, r2_client, session=session, timeout=timeout, retries=retries,
                                        retry_backoff=retry_backoff, force_r2_get=force_r2_get)
    parsed = parse_blog_resource_url(url)
    check = {"url": url, "object_key": parsed.object_key if parsed else None}
    r2 = {"state": "r2_skipped"}
    if not parsed:
        try:
            public_url = urljoin(HEXO_ORIGIN, url) if url.startswith("/") and not url.startswith("//") else url
            candidate = urlsplit(public_url)
            valid = (candidate.scheme in {"http", "https"} and candidate.hostname and candidate.username is None
                     and source_filename(public_url) != "blog.nanabunnonijyuuni.com")
        except ValueError:
            valid = False
        check["url_type"] = "legacy_alist" if valid and extract_legacy_blog_relative_path(url) else "external_or_invalid"
        public = _public_check(session, public_url, timeout, retries, retry_backoff) if valid else {"state": "public_unchecked"}
        return dict(check, status="non_r2_url" if valid else "invalid_url", public_check=public, r2_check=r2)
    public = _public_check(session, url, timeout, retries, retry_backoff)
    if r2_client is not None:
        r2 = check_r2_object(r2_client, parsed, public, force_r2_get)
    return dict(check, status=_diagnose(public, r2), public_check=public, r2_check=r2)


def resource_identity(url):
    parsed = parse_blog_resource_url(url)
    if parsed:
        return ("r2", parsed.object_key)
    try:
        parts = urlsplit(url)
        return ("url", urlunsplit(parts._replace(fragment="")))
    except ValueError:
        return ("url", url)


def scan_resources(refs, *, workers=8, timeout=20, retries=3, no_r2=False, verify_r2_bytes=False, show_progress=False):
    grouped = {}
    for url in refs:
        grouped.setdefault(resource_identity(url), []).append(url)

    clients = local()
    sessions = []

    def scan(urls):
        if not hasattr(clients, "public"):
            clients.public = requests.Session()
            sessions.append(clients.public)
            clients.storage = None if no_r2 else R2Client(max_retries=retries)
            if clients.storage is not None:
                sessions.append(clients.storage.session)
        # Prefer the actual unadorned URL when it is referenced alongside decorated variants.
        url = min(urls, key=lambda value: ("?" in value or "#" in value, value))
        resource = check_image_resource(url, clients.storage, session=clients.public, timeout=timeout,
                                        retries=retries, force_r2_get=verify_r2_bytes)
        references = {}
        for alias in urls:
            for ref in refs[alias]:
                key = (ref.filepath, ref.post_id)
                if key not in references:
                    references[key] = asdict(ref)
                else:
                    locations = references[key]["locations"]
                    references[key]["locations"] = sorted(set(locations) | set(ref.locations))
        return dict(resource, aliases=sorted(urls), references=list(references.values()))

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = pool.map(scan, grouped.values())
            if show_progress and len(grouped) > 10:
                results = tqdm(results, total=len(grouped), desc="Checking images", unit="image", mininterval=5)
            return list(results)
    finally:
        for session in sessions:
            session.close()


def write_json_report(path, report):
    if path.suffix.lower() != ".json" or path.is_symlink():
        raise ValueError("Report output must be a regular .json path")
    atomic_write(path, (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog="Run locally on demand. The Daily Update workflow does not invoke this tool.")
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--posts-dir", type=Path)
    sources.add_argument("--files", nargs="+", type=Path)
    parser.add_argument("--post-ids", nargs="+", default=[])
    parser.add_argument("--member")
    parser.add_argument("--status", choices=("active", "graduated"), help="Filter posts by the author’s roster status")
    parser.add_argument("--date-from")
    parser.add_argument("--date-to")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--no-r2", action="store_true")
    parser.add_argument("--verify-r2-bytes", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--exit-zero", action="store_true")
    args = parser.parse_args(argv)
    load_dotenv()
    member = resolve_member(args.member) if args.member else None
    if args.member and member is None:
        parser.error("Unknown member")
    if any(day is not None and not is_valid_date(day) for day in (args.date_from, args.date_to)):
        parser.error("Dates must use YYYY-MM-DD")
    if args.date_from and args.date_to and args.date_from > args.date_to:
        parser.error("Start date follows end date")
    if min(args.workers, args.retries, args.timeout) <= 0 or (args.limit is not None and args.limit <= 0):
        parser.error("Workers, retries, timeout and limit must be positive")
    if args.posts_dir is not None and not args.posts_dir.is_dir():
        parser.error("Posts directory does not exist")
    if not args.no_r2 and not R2Client().connect():
        return 1
    paths = args.files or sorted(args.posts_dir.rglob("*.md"))
    refs, count, errors = collect_references(paths, post_ids=args.post_ids, member=member.id if member else None,
                                            status=args.status, date_from=args.date_from, date_to=args.date_to, limit=args.limit)
    resources = scan_resources(refs, workers=args.workers, timeout=args.timeout, retries=args.retries,
                               no_r2=args.no_r2, verify_r2_bytes=args.verify_r2_bytes, show_progress=True)
    counts = Counter(resource["status"] for resource in resources)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scan_scope": {"posts_dir": str(args.posts_dir) if args.posts_dir else None,
                       "files": [str(path) for path in args.files or []], "post_ids": args.post_ids,
                       "member": member.id if member else None, "status": args.status, "date_from": args.date_from,
                       "date_to": args.date_to, "limit": args.limit},
        "r2_checked": not args.no_r2, "errors": errors,
        "summary": {"total_posts": count, "total_refs": sum(map(len, refs.values())),
                    "unique_urls": len(refs), "unique_resources": len(resources), "statuses": dict(counts)},
        "resources": resources,
        "repair_candidates": [resource["url"] for resource in resources if resource["status"] in REPAIRABLE],
    }
    if args.output:
        try:
            write_json_report(args.output, report)
        except (OSError, ValueError) as error:
            print(f"[ERROR] Could not write report: {error}")
            return 1
    print(f"[INFO] {count} posts, {len(refs)} URLs, {len(resources)} unique resources")
    for status, total in sorted(counts.items()):
        print(f"  {status}: {total}")
    for error in errors:
        print(f"[ERROR] {error['filepath']}: {error['error']}")
    if not count or errors or counts.get("r2_auth_error") or counts.get("r2_error"):
        return 1
    return 0 if args.exit_zero or counts["healthy"] == len(resources) else 2


if __name__ == "__main__":
    raise SystemExit(main())
