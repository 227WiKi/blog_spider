#!/usr/bin/env python3
import argparse
import re
from pathlib import Path
from urllib.parse import urlsplit

from blog_resource_urls import (
    DEFAULT_BLOG_RESOURCE_BASE_URL,
    LEGACY_R2_BLOG_RESOURCE_BASE_URL,
    migrate_r2_blog_resource_url,
)

TEXT_SUFFIXES = {
    ".html",
    ".htm",
    ".json",
    ".md",
    ".yaml",
    ".yml",
}
SKIP_DIRS = {".git", "node_modules", ".venv"}


def _validate_base_url(url, label):
    parsed = urlsplit(url.rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError(f"Invalid {label}: {url}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label} must not include a query or fragment: {url}")
    return parsed


def build_r2_url_pattern(old_base_url=LEGACY_R2_BLOG_RESOURCE_BASE_URL):
    parsed = _validate_base_url(old_base_url, "old base URL")
    host_and_path = re.escape(parsed.netloc + parsed.path + "/")
    return re.compile(rf"https?://{host_and_path}[^\s\"'<>\)\]]+", re.IGNORECASE)


def transform_text(
    text,
    old_base_url=LEGACY_R2_BLOG_RESOURCE_BASE_URL,
    new_base_url=DEFAULT_BLOG_RESOURCE_BASE_URL,
):
    pattern = build_r2_url_pattern(old_base_url)
    _validate_base_url(new_base_url, "new base URL")
    mappings = []
    unrecognized = []

    def replace(match):
        old_url = match.group(0)
        new_url = migrate_r2_blog_resource_url(
            old_url,
            old_base_url=old_base_url,
            new_base_url=new_base_url,
        )
        if new_url is None:
            unrecognized.append(old_url)
            return old_url
        mappings.append((old_url, new_url))
        return new_url

    return pattern.sub(replace, text), mappings, unrecognized


def iter_files(paths):
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_file():
            yield path
            continue
        if not path.exists():
            raise FileNotFoundError(path)
        for candidate in sorted(path.rglob("*")):
            if (
                candidate.is_file()
                and candidate.suffix.lower() in TEXT_SUFFIXES
                and not SKIP_DIRS.intersection(candidate.relative_to(path).parts)
            ):
                yield candidate


def migrate_paths(
    paths,
    write=False,
    old_base_url=LEGACY_R2_BLOG_RESOURCE_BASE_URL,
    new_base_url=DEFAULT_BLOG_RESOURCE_BASE_URL,
):
    build_r2_url_pattern(old_base_url)
    _validate_base_url(new_base_url, "new base URL")

    all_mappings = []
    all_unrecognized = []
    changed_files = []

    for path in iter_files(paths):
        original = path.read_text(encoding="utf-8")
        migrated, mappings, unrecognized = transform_text(
            original,
            old_base_url=old_base_url,
            new_base_url=new_base_url,
        )
        all_mappings.extend((path, old, new) for old, new in mappings)
        all_unrecognized.extend((path, url) for url in unrecognized)
        if migrated != original:
            changed_files.append(path)
            if write:
                path.write_text(migrated, encoding="utf-8")

    return changed_files, all_mappings, all_unrecognized


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Migrate recognized Cloudflare R2 blog URLs to Backblaze B2."
    )
    parser.add_argument("paths", nargs="+", help="Files or directories to scan")
    parser.add_argument(
        "--write",
        action="store_true",
        help="Apply changes (the default is a dry-run)",
    )
    parser.add_argument(
        "--show-all",
        action="store_true",
        help="Print every mapping instead of the first 50 unique mappings",
    )
    parser.add_argument(
        "--old-base-url",
        default=LEGACY_R2_BLOG_RESOURCE_BASE_URL,
        help=f"Source R2 blog base URL (default: {LEGACY_R2_BLOG_RESOURCE_BASE_URL})",
    )
    parser.add_argument(
        "--new-base-url",
        default=DEFAULT_BLOG_RESOURCE_BASE_URL,
        help=f"Target B2 blog base URL (default: {DEFAULT_BLOG_RESOURCE_BASE_URL})",
    )
    args = parser.parse_args(argv)

    changed_files, mappings, unrecognized = migrate_paths(
        args.paths,
        write=args.write,
        old_base_url=args.old_base_url,
        new_base_url=args.new_base_url,
    )
    unique_mappings = list(dict.fromkeys((old, new) for _, old, new in mappings))
    display_limit = len(unique_mappings) if args.show_all else 50

    print("Mode:", "WRITE" if args.write else "DRY-RUN (no files changed)")
    for old, new in unique_mappings[:display_limit]:
        print(f"{old} -> {new}")
    if len(unique_mappings) > display_limit:
        print(
            f"... {len(unique_mappings) - display_limit} more unique mappings; "
            "use --show-all to display them."
        )

    print(f"Matched URL occurrences: {len(mappings)}")
    print(f"Unique recognized URLs: {len(unique_mappings)}")
    print(f"Files that {'changed' if args.write else 'would change'}: {len(changed_files)}")

    if unrecognized:
        print("Unrecognized R2 blog URLs (left unchanged):")
        for path, url in dict.fromkeys(unrecognized):
            print(f"  {path}: {url}")
        print(f"Unrecognized occurrences: {len(unrecognized)}")


if __name__ == "__main__":
    main()
