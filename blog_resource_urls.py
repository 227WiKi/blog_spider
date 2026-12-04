import os
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote, unquote, urlsplit


DEFAULT_BLOG_RESOURCE_BASE_URL = "https://blog-res.227wiki.eu.org"
LEGACY_R2_BLOG_RESOURCE_BASE_URL = "https://res.227wiki.eu.org/archive/blog"
LEGACY_BLOG_RESOURCE_HOST = "files.227wiki.eu.org"
LEGACY_BLOG_RESOURCE_PREFIX = "/d/Backup/Blog/"

_RESERVED_FIRST_SEGMENTS = {"archive", "backup", "blog", "d"}
_KNOWN_BROKEN_FILENAMES = {"blog.nanabunnonijyuuni.com"}


def _env_has_value(name):
    return bool((os.getenv(name) or "").strip())


def storage_backend_from_env():
    """Return 'b2', 'r2', or None based on configured storage environment variables."""
    backend = (os.getenv("STORAGE_BACKEND") or "").strip().lower()
    if backend in {"b2", "r2"}:
        return backend
    if any(_env_has_value(name) for name in ("B2_BUCKET_NAME", "B2_ACCESS_KEY_ID", "B2_ENDPOINT")):
        return "b2"
    if any(_env_has_value(name) for name in ("R2_ACCOUNT_ID", "R2_BUCKET_NAME", "R2_ACCESS_KEY_ID", "R2_ENDPOINT")):
        return "r2"
    return None


def blog_resource_base_url():
    configured = (os.getenv("BLOG_RESOURCE_BASE_URL") or "").strip()
    if configured:
        return configured.rstrip("/")
    return DEFAULT_BLOG_RESOURCE_BASE_URL


def _validate_relative_path(relative_path):
    if not relative_path or relative_path.startswith("/"):
        return False

    parts = relative_path.split("/")
    if len(parts) < 2 or any(part in {"", ".", ".."} for part in parts):
        return False
    if parts[0].lower() in _RESERVED_FIRST_SEGMENTS:
        return False

    filename = parts[-1]
    if filename in _KNOWN_BROKEN_FILENAMES or ";base64," in filename:
        return False
    return True


def build_blog_resource_url(relative_path, base_url=None):
    """Build a public blog resource URL without decoding or normalizing its path."""
    parsed = urlsplit(relative_path)
    if parsed.scheme or parsed.netloc or not _validate_relative_path(parsed.path):
        raise ValueError(f"Invalid blog resource relative path: {relative_path}")

    result = f"{(base_url or blog_resource_base_url()).rstrip('/')}/{parsed.path}"
    if parsed.query:
        result += f"?{parsed.query}"
    if parsed.fragment:
        result += f"#{parsed.fragment}"
    return result


def encode_blog_resource_path(author, filename):
    """Encode source names for a URL while leaving their spelling and case intact."""
    if not author or not filename or "/" in author or "/" in filename:
        raise ValueError("Author and filename must each be a single path segment")
    safe = "-._~"
    return f"{quote(author, safe=safe)}/{quote(filename, safe=safe)}"


def source_filename(url):
    """Return the original filename represented by an HTTP(S) source URL."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    encoded_name = parsed.path.rsplit("/", 1)[-1]
    if not encoded_name:
        return None
    filename = unquote(encoded_name)
    if filename in {".", ".."} or "/" in filename or "\x00" in filename:
        return None
    return filename


def extract_legacy_blog_relative_path(url):
    """Extract only the real blog-relative path from a recognized AList URL."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    if (parsed.hostname or "").lower() != LEGACY_BLOG_RESOURCE_HOST:
        return None
    if not parsed.path.startswith(LEGACY_BLOG_RESOURCE_PREFIX):
        return None

    relative_path = parsed.path[len(LEGACY_BLOG_RESOURCE_PREFIX):]
    if not _validate_relative_path(relative_path):
        return None
    return relative_path


def migrate_legacy_blog_resource_url(url, base_url=None):
    """Map a recognized legacy AList blog URL to the configured blog resource base URL."""
    parsed = urlsplit(url)
    relative_path = extract_legacy_blog_relative_path(url)
    if relative_path is None:
        return None

    migrated = build_blog_resource_url(relative_path, base_url=base_url)
    if parsed.query:
        migrated += f"?{parsed.query}"
    if parsed.fragment:
        migrated += f"#{parsed.fragment}"
    return migrated


def extract_r2_blog_relative_path(url, old_base_url=None):
    """Extract only the real blog-relative path from a recognized R2 blog URL."""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        return None
    try:
        parsed = urlsplit(url)
        base = urlsplit((old_base_url or LEGACY_R2_BLOG_RESOURCE_BASE_URL).rstrip("/"))
        if (
            parsed.scheme not in {"http", "https"}
            or base.scheme not in {"http", "https"}
            or not parsed.hostname
            or not base.hostname
            or parsed.username is not None
            or (parsed.hostname, parsed.port) != (base.hostname, base.port)
        ):
            return None
        path_prefix = base.path + "/"
        if not parsed.path.startswith(path_prefix):
            return None
        relative_path = parsed.path[len(path_prefix):]
        if not _validate_relative_path(relative_path) or re.search(r"%(?![0-9a-fA-F]{2})", relative_path):
            return None
        parts = [unquote(part, errors="strict") for part in relative_path.split("/")]
    except ValueError:
        return None
    if any(part in {"", ".", ".."} or re.search(r"[\x00-\x1f\x7f/\\]", part) for part in parts):
        return None
    if not _validate_relative_path("/".join(parts)):
        return None
    return relative_path


def migrate_r2_blog_resource_url(url, old_base_url=None, new_base_url=None):
    """Map a recognized R2 blog URL to the new blog resource base URL, preserving query/fragment."""
    relative_path = extract_r2_blog_relative_path(url, old_base_url=old_base_url)
    if relative_path is None:
        return None

    parsed = urlsplit(url)
    migrated = build_blog_resource_url(relative_path, base_url=new_base_url)
    if parsed.query:
        migrated += f"?{parsed.query}"
    if parsed.fragment:
        migrated += f"#{parsed.fragment}"
    return migrated


@dataclass(frozen=True)
class ParsedBlogResourceUrl:
    url: str
    relative_path: str
    author: str
    filename: str
    object_key: str
    query: str
    fragment: str


def r2_blog_prefix():
    backend = storage_backend_from_env()
    if backend == "b2":
        if "B2_PREFIX" in os.environ:
            return os.environ["B2_PREFIX"].strip("/")
        return ""
    if backend == "r2":
        if "R2_BLOG_PREFIX" in os.environ:
            return os.environ["R2_BLOG_PREFIX"].strip("/")
        return "archive/blog"
    if "B2_PREFIX" in os.environ:
        return os.environ["B2_PREFIX"].strip("/")
    if "R2_BLOG_PREFIX" in os.environ:
        return os.environ["R2_BLOG_PREFIX"].strip("/")
    return ""


def parse_blog_resource_url(url, base_url=None, r2_prefix=None) -> Optional[ParsedBlogResourceUrl]:
    """Reverse the public URL mapping without losing the original key spelling."""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        return None
    try:
        parsed = urlsplit(url)
        base = urlsplit((base_url or blog_resource_base_url()).rstrip("/"))
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname or parsed.username is not None
            or (parsed.scheme, parsed.hostname, parsed.port) != (base.scheme, base.hostname, base.port)
        ):
            return None
        path_prefix = base.path + "/"
        if not parsed.path.startswith(path_prefix):
            return None
        relative_path = parsed.path[len(path_prefix):]
        if not _validate_relative_path(relative_path) or re.search(r"%(?![0-9a-fA-F]{2})", relative_path):
            return None
        parts = [unquote(part, errors="strict") for part in relative_path.split("/")]
    except ValueError:
        return None
    if any(part in {"", ".", ".."} or re.search(r"[\x00-\x1f\x7f/\\]", part) for part in parts):
        return None
    if not _validate_relative_path("/".join(parts)):
        return None
    prefix = r2_blog_prefix() if r2_prefix is None else r2_prefix.strip("/")
    author, *filename_parts = parts
    filename = "/".join(filename_parts)
    key = "/".join(filter(None, (prefix, author, filename)))
    return ParsedBlogResourceUrl(url, relative_path, author, filename, key, parsed.query, parsed.fragment)


def is_blog_resource_url(url, base_url=None):
    return parse_blog_resource_url(url, base_url=base_url) is not None
