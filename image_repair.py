"""Local manual maintenance tool for previewing or restoring damaged R2 blog images at their existing keys."""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests
from dotenv import load_dotenv

from blog_resource_urls import encode_blog_resource_path, parse_blog_resource_url, source_filename
from image_health import REPAIRABLE, check_image_resource, check_r2_object, collect_references, resource_identity, scan_resources, write_json_report
from image_utils import download_and_validate_image
from post_contract import is_valid_date
from r2_client import R2Client
from scraper import BASE_URL, BLOG_LIST_URL, HEADERS, fetch_official_soup, parse_official_list

HASHED_FILENAME = re.compile(r"(.+)-([0-9a-f]{8})(\.[^./]+)")
FAILURES = {"unresolved_source", "download_failed", "validation_failed", "live_check_failed",
            "upload_failed", "verification_failed", "skipped_concurrent_change"}


def normalized_title(text):
    return " ".join(unescape(text).split())


class OfficialBlogLocator:
    def __init__(self, session, max_pages=200):
        self.session = session
        self.max_pages = max_pages
        self.pages = {}
        self.details = {}

    def _list_page(self, number):
        if number not in self.pages:
            page = fetch_official_soup(self.session, f"{BLOG_LIST_URL}?page={number}")
            self.pages[number] = parse_official_list(page, number)
        return self.pages[number]

    def _article_images(self, post):
        url = urljoin(BASE_URL, post.link)
        detail = urlsplit(url)
        if not post.link or f"{detail.scheme}://{detail.netloc}" != BASE_URL:
            raise ValueError("Official article has no trusted detail URL")
        if url not in self.details:
            soup = fetch_official_soup(self.session, url)
            content = soup.find("div", class_="blog_detail__main")
            if content is None:
                raise ValueError("Missing official article content")
            images = [urljoin(url, tag["src"]) for tag in content.find_all("img", src=True) if tag["src"].strip()]
            self.details[url] = images
        return [*self.details[url], *([post.cover] if post.cover else [])]

    def locate(self, parsed, references):
        refs = [ref for ref in references if ref.get("author_en") == parsed.author and is_valid_date(ref.get("date"))]
        if not refs:
            return None, "No referring article with a matching member and date"
        ids = {ref["post_id"] for ref in refs if isinstance(ref.get("post_id"), str)}
        titles = {(ref["date"], normalized_title(ref.get("title") or "")) for ref in refs}
        oldest = min(ref["date"] for ref in refs)
        exact, fallback = {}, {}
        for number in range(self.max_pages):
            posts = self._list_page(number)
            if not posts:
                break
            for post in posts:
                if post.author_en != parsed.author:
                    continue
                if post.get_id() in ids:
                    exact[post.link] = post
                if (post.date, normalized_title(post.title)) in titles:
                    fallback[post.link] = post
            dates = [post.date for post in posts if is_valid_date(post.date)]
            if dates and min(dates) < oldest:
                break
        else:
            return None, "Official page limit reached before the complete article date range"
        matched = exact or fallback
        if not matched:
            return None, "official_post_not_found"
        if not exact and len(matched) > 1:
            return None, "ambiguous_source: multiple official articles match member, date and title"
        sources = {}
        for post in matched.values():
            expected = unquote(encode_blog_resource_path(post.author_en, parsed.filename))
            if expected != unquote(parsed.relative_path):
                continue
            for image in self._article_images(post):
                filename = source_filename(image)
                parts = urlsplit(image)
                if filename and parts.scheme == "https" and parts.hostname and parts.username is None:
                    sources.setdefault(filename, set()).add(urlunsplit(parts._replace(fragment="")))
        candidates = sources.get(parsed.filename, set())
        hashed = HASHED_FILENAME.fullmatch(parsed.filename)
        if not candidates and hashed:
            stem, prefix, extension = hashed.groups()
            for url in sorted(sources.get(stem + extension, ())):
                download = download_and_validate_image(self.session, url)
                if download.ok and download.validation.md5.startswith(prefix):
                    candidates.add(url)
        if len(candidates) != 1:
            return None, "ambiguous_source" if candidates else "filename_not_found_in_official_post"
        return candidates.pop(), None


def select_candidates(resources):
    selected = {}
    skipped = []
    for item in resources:
        url = item.get("url")
        parsed = parse_blog_resource_url(url)
        if (item.get("status") not in REPAIRABLE or not parsed
                or parsed.object_key != item.get("object_key")):
            skipped.append({"url": url, "status": "skipped_not_repairable", "diagnosis": item.get("status")})
            continue
        if parsed.object_key not in selected:
            selected[parsed.object_key] = (parsed, [])
        selected[parsed.object_key][1].extend(item.get("references", []))
    return list(selected.values()), skipped


def repair_images(resources, locator, r2_client=None, *, execute=False, max_repairs=50, timeout=20, retries=3):
    candidates, results = select_candidates(resources)
    if execute and len(candidates) > max_repairs:
        raise ValueError(f"{len(candidates)} candidates exceed --max-repairs {max_repairs}")
    if execute and r2_client is None:
        raise ValueError("R2 credentials are required for execution")
    for parsed, refs in candidates:
        result = {"url": parsed.url, "object_key": parsed.object_key}
        try:
            source_url, reason = locator.locate(parsed, refs)
            if source_url:
                result["source_url"] = source_url
                result.update(_restore(parsed, source_url, locator.session, r2_client, execute, timeout, retries))
            else:
                result.update(status="unresolved_source", reason=reason)
        except (requests.RequestException, OSError, RuntimeError, ValueError) as error:
            result.update(status="unresolved_source", reason=str(error))
        results.append(result)
    return results


def _restore(parsed, source_url, session, r2_client, execute, timeout, retries):
    source = download_and_validate_image(session, source_url, timeout=timeout, max_retries=retries)
    if not source.ok:
        return {"status": "validation_failed" if source.validation else "download_failed", "reason": source.error}
    if source_filename(source_url) != parsed.filename:
        hashed = HASHED_FILENAME.fullmatch(parsed.filename)
        if not hashed or not source.validation.md5.startswith(hashed[2]):
            return {"status": "validation_failed", "reason": "Source image no longer matches the key's content hash"}
    if not execute:
        return {"status": "ready", "source_sha256": source.validation.sha256, "size": source.validation.size}
    live = check_r2_object(r2_client, parsed, force_r2_get=True)
    state = live["state"]
    if state == "r2_ok":
        return {"status": "skipped_healthy"}
    supports_conditional = bool(getattr(r2_client, "supports_conditional_writes", True))
    if state == "r2_missing":
        condition = {"if_none_match": "*"} if supports_conditional else {}
    elif state == "r2_corrupted":
        if supports_conditional:
            etag = live.get("get", {}).get("etag")
            if not etag:
                return {"status": "live_check_failed", "reason": f"Cannot safely update R2 object in state {state}", "live": live}
            if not etag.strip('"') or etag.strip('"') == "*" or etag.startswith("W/") or "," in etag:
                return {"status": "live_check_failed", "reason": "R2 did not provide a strong object ETag"}
            condition = {"if_match": etag}
        else:
            condition = {}
    else:
        return {"status": "live_check_failed", "reason": f"Cannot safely update R2 object in state {state}", "live": live}
    upload = r2_client.put_object(parsed.object_key, source.data, filename=parsed.filename, verify_head=True, **condition)
    if upload.precondition_failed:
        return {"status": "skipped_concurrent_change", "reason": "R2 object changed before the conditional write"}
    if not upload.ok:
        return {"status": "upload_failed", "reason": upload.error}
    checked = check_image_resource(parsed.url, r2_client, timeout=timeout, retries=retries, force_r2_get=True)
    r2_validation = checked["r2_check"].get("validation") or {}
    public_validation = checked["public_check"].get("validation") or {}
    expected = source.validation.sha256
    if checked["r2_check"]["state"] != "r2_ok" or r2_validation.get("sha256") != expected:
        status = "verification_failed"
    elif checked["status"] != "healthy" or public_validation.get("sha256") != expected:
        status = "repaired_r2_ok_cdn_pending"
    else:
        status = "repaired_verified"
    return {"status": status, "verification": checked}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog="Run locally on demand. The Daily Update workflow does not invoke this tool.")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--report", type=Path)
    inputs.add_argument("--posts-dir", type=Path)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--urls", nargs="+")
    scope.add_argument("--post-ids", nargs="+")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Preview without changing R2 (default)")
    modes.add_argument("--execute", action="store_true", help="Write confirmed damaged objects to their existing keys")
    parser.add_argument("--max-repairs", type=int, default=50)
    parser.add_argument("--max-pages", type=int, default=200)
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    load_dotenv()
    if min(args.max_repairs, args.max_pages, args.timeout, args.retries) <= 0:
        parser.error("Limits, timeout and retries must be positive")
    if args.posts_dir is not None and (not args.posts_dir.is_dir() or not (args.urls or args.post_ids)):
        parser.error("Specify an existing posts directory and --urls or --post-ids")
    if args.report and (args.urls or args.post_ids):
        parser.error("Scope filters apply to --posts-dir")
    r2 = R2Client(max_retries=args.retries) if args.execute or args.posts_dir else None
    if r2 and not r2.connect():
        return 1
    try:
        if args.report:
            report = json.loads(args.report.read_text(encoding="utf-8"))
            resources = report["resources"]
            if not isinstance(resources, list) or not all(isinstance(resource, dict) for resource in resources):
                raise ValueError("Invalid health report resources")
        else:
            refs, count, errors = collect_references(sorted(args.posts_dir.rglob("*.md")), post_ids=args.post_ids or [])
            if not count or errors:
                raise ValueError(f"Could not read target posts: {errors}")
            if args.urls:
                targets = {resource_identity(url) for url in args.urls}
                refs = {url: references for url, references in refs.items() if resource_identity(url) in targets}
                if targets - {resource_identity(url) for url in refs}:
                    raise ValueError("Some requested URLs were not found in the selected articles")
            resources = scan_resources(refs, timeout=args.timeout, retries=args.retries)
        if args.output and (args.output.suffix.lower() != ".json" or args.output.is_symlink() or not args.output.parent.is_dir()
                            or (args.report and args.output.resolve() == args.report.resolve())):
            raise ValueError("Choose a separate .json report path with an existing parent directory")
        with requests.Session() as session:
            session.headers.update(HEADERS)
            locator = OfficialBlogLocator(session, max_pages=args.max_pages)
            results = repair_images(resources, locator, r2, execute=args.execute, max_repairs=args.max_repairs,
                                     timeout=args.timeout, retries=args.retries)
        counts = Counter(result["status"] for result in results)
        report = {"generated_at": datetime.now(timezone.utc).isoformat(), "mode": "execute" if args.execute else "preview",
                  "summary": dict(counts), "resources": results}
        if args.output:
            write_json_report(args.output, report)
    except (KeyError, TypeError, OSError, ValueError) as error:
        print(f"[ERROR] {error}")
        return 1
    finally:
        if r2:
            r2.session.close()
    print(f"[INFO] Repair {report['mode']} ({len(results)} resources)")
    for status, count in sorted(counts.items()):
        print(f"  {status}: {count}")
    for result in results:
        if result["status"] != "skipped_not_repairable":
            print(f"  {result['status']} {result['url']} {result.get('reason', '')}".rstrip())
    if args.execute:
        failures = FAILURES | {"repaired_r2_ok_cdn_pending"}
        return int(any(status in failures for status in counts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
