import os
import hashlib
import re
import requests
import sys
import tempfile
import time
from pathlib import Path
from bs4 import BeautifulSoup
from dataclasses import dataclass
from urllib.parse import urljoin
from tqdm import tqdm
from blog_resource_urls import (
    build_blog_resource_url,
    encode_blog_resource_path,
    source_filename,
)
from image_utils import TRANSIENT_STATUSES, download_and_validate_image
from members import NAME_MAP, resolve_member
from post_contract import BLOCKED_TAGS, atomic_write, has_visible_content, is_valid_date, serialize_frontmatter, validate_post
from r2_client import R2Client

# Constants
BASE_URL = "https://nanabunnonijyuuni-mobile.com"
BLOG_LIST_URL = f"{BASE_URL}/s/n110/diary/official_blog/list"
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/112.0.0.0 Safari/537.36'
}

@dataclass
class BlogPost:
    title: str
    author_raw: str
    author_en: str
    date: str
    description: str
    link: str
    cover: str
    
    def get_id(self):
        raw_str = f"{self.author_en}-{self.date}-{self.title}"
        return hashlib.md5(raw_str.encode('utf-8')).hexdigest()

def fetch_official_soup(session, url):
    for attempt in range(1, 4):
        try:
            with session.get(url, timeout=15) as response:
                if response.status_code == 200:
                    return BeautifulSoup(response.text, "html.parser")
                if response.status_code not in TRANSIENT_STATUSES:
                    raise RuntimeError(f"HTTP {response.status_code} for {url}")
                error = f"HTTP {response.status_code}"
        except requests.RequestException as exc:
            error = str(exc)
        if attempt < 3:
            time.sleep(attempt)
    raise RuntimeError(f"Unable to fetch {url}: {error}")

def parse_official_list(soup, page_num):
    if not soup:
        raise RuntimeError("Missing official list page")
    if "記事がありません" in soup.text:
        return []

    selectors = ("title", "txt", "more", "thumb")
    columns = [soup.select(f"div.blog-list__{key}") for key in selectors]
    if not columns[0] or len({len(column) for column in columns}) != 1:
        raise RuntimeError(f"Unexpected official list layout on page {page_num}")
    posts = []
    for title_box, description_box, more_box, thumb_box in zip(*columns):
        date_tag = title_box.find("p", class_="date")
        title_tag = title_box.find("p", class_="title")
        name_tag = title_box.find("p", class_="name")
        description_tag = description_box.find("p", class_="txt")
        link_tag = more_box.find("a")
        image_tag = thumb_box.find("img")
        raw_author = name_tag.get_text(strip=True) if name_tag else ""
        member = resolve_member(raw_author)
        raw_date = date_tag.get_text(strip=True) if date_tag else ""
        date = raw_date.replace(".", "-").replace("/", "-")
        description = " ".join(description_tag.get_text().split()) if description_tag else ""
        style = image_tag.get("style", "") if image_tag else ""
        thumbnail = re.search(r"url\((.*?)\)", style)
        cover = urljoin(BASE_URL, thumbnail[1].strip(" \"'")) if thumbnail and "noimage.jpg" not in style else ""
        posts.append(BlogPost(
            title_tag.get_text() if title_tag else "", member.name_ja if member else raw_author,
            member.id if member else "unknown", date, description,
            link_tag.get("href", "") if link_tag else "", cover,
        ))
    return posts

class BlogScraper:
    def __init__(self, storage_client=None):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.base_dir = os.path.dirname(os.path.abspath(__file__))
        
        self.latest_file = os.path.join(self.base_dir, "latest")
        self.output_root = os.path.join(self.base_dir, "blog_output")
        self.updates_dir = os.path.join(self.base_dir, "updates")
        self.new_posts_count = 0
        self.uploaded_resources = {}
        self.uploaded_urls = {}
        # [新增] 用于记录本次更新的作者
        self.updated_authors = set()
        
        # Object storage remains the uploader so generated URLs are never published first.
        self.storage = storage_client or R2Client()
        raw_label = getattr(self.storage, "backend_label", None)
        backend_label = raw_label if isinstance(raw_label, str) else "Cloudflare R2"
        print(f"[INFO] Initializing {backend_label} connection...")
        if not self.storage.connect():
            print(f"[ERROR] Failed to configure {backend_label}. Exiting.")
            sys.exit(1)

    def get_soup(self, url):
        return fetch_official_soup(self.session, url)

    def parse_list_page(self, page_num):
        return parse_official_list(self.get_soup(f"{BLOG_LIST_URL}?page={page_num}"), page_num)

    @staticmethod
    def _disambiguate_filename(filename, digest):
        stem, extension = os.path.splitext(filename)
        return f"{stem}-{digest[:8]}{extension}"

    def _remote_object_state(self, author_en, filename, validation):
        if not (hasattr(self.storage, "head_object") and hasattr(self.storage, "build_object_key")):
            return "absent"
        key = self.storage.build_object_key(author_en, filename)
        existing = self.storage.head_object(key)
        if existing.exists:
            etag = (existing.etag or "").strip('"').lower()
            if existing.content_length == validation.size and etag == validation.md5:
                return "identical"
            return "different"
        if existing.status_code == 404 and not existing.is_transient_error:
            return "absent"
        raise RuntimeError(f"R2 HeadObject failed for {key}: {existing.error}")

    def _ensure_uploaded(self, author_en, filename, data, validation):
        relative_path = encode_blog_resource_path(author_en, filename)
        known_md5 = self.uploaded_resources.get(relative_path)
        if known_md5 is not None:
            return "ok" if known_md5 == validation.md5 else "different"
        state = self._remote_object_state(author_en, filename, validation)
        if state == "identical":
            return "ok"
        if state == "different":
            return "different"

        if hasattr(self.storage, "put_object") and hasattr(self.storage, "build_object_key"):
            key = self.storage.build_object_key(author_en, filename)
            put_kwargs = {"filename": filename}
            if getattr(self.storage, "supports_conditional_writes", True):
                put_kwargs["if_none_match"] = "*"
            upload = self.storage.put_object(key, data, **put_kwargs)
            if upload.ok:
                return "ok"
            if upload.precondition_failed:
                state = self._remote_object_state(author_en, filename, validation)
                return "ok" if state == "identical" else "different"
            raise RuntimeError(f"R2 upload failed for {relative_path}: {upload.error}")

        path = Path(self.updates_dir) / author_en / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, data)
        if not self.storage.upload_file(str(path), author_en):
            raise RuntimeError(f"R2 upload failed for {relative_path}")
        return "ok"

    def handle_image(self, url, author_en):
        filename = source_filename(url)
        if filename is None:
            return None
        cache_key = (author_en, url)
        if cache_key in self.uploaded_urls:
            return self.uploaded_urls[cache_key]

        download = download_and_validate_image(self.session, url)
        if not download.ok:
            raise RuntimeError(f"Image download failed for {url}: {download.error}")
        validation = download.validation
        if self._ensure_uploaded(author_en, filename, download.data, validation) == "different":
            filename = self._disambiguate_filename(filename, validation.md5)
            if self._ensure_uploaded(author_en, filename, download.data, validation) == "different":
                raise RuntimeError(f"R2 key collision on disambiguated filename {author_en}/{filename}")

        relative_path = encode_blog_resource_path(author_en, filename)
        public_url = build_blog_resource_url(relative_path)
        self.uploaded_resources[relative_path] = validation.md5
        self.uploaded_urls[cache_key] = public_url
        return public_url

    def process_content(self, post):
        if not resolve_member(post.author_raw) or post.author_en == "unknown":
            raise RuntimeError(f"Unknown member {post.author_raw!r}")
        if not is_valid_date(post.date) or not post.link:
            raise RuntimeError("Invalid post date or missing official link")
        full_link = urljoin(BASE_URL, post.link)
        soup = self.get_soup(full_link)
        content = soup.find("div", class_="blog_detail__main") if soup else None
        if content is None:
            raise RuntimeError("Missing blog_detail__main")
        for tag in content.select(".btnTweet"):
            tag.decompose()
        for tag in content.find_all(list(BLOCKED_TAGS)):
            tag.decompose()
        for paragraph in content.find_all("p", style=True):
            paragraph["style"] = re.sub(r"(?:^|(?<=;))\s*(?:caret-color|color)\s*:[^;]+;?", "", paragraph["style"])
        for image in content.find_all("img"):
            source = image.get("src", "").strip()
            new_link = self.handle_image(urljoin(full_link, source), post.author_en) if source else None
            if not new_link:
                raise RuntimeError(f"Missing or unsupported image source: {source!r}")
            image["src"] = new_link
            image.attrs.pop("srcset", None)
        if post.cover.strip():
            cover = self.handle_image(post.cover, post.author_en)
            if not cover:
                raise RuntimeError(f"Unsupported cover source: {post.cover!r}")
            post.cover = cover
        body = str(content)
        if not has_visible_content(body):
            raise RuntimeError("Empty blog content")
        return body

    def save_markdown(self, post, content_html):
        filename = f"{post.get_id()}.md"
        frontmatter = serialize_frontmatter(post.title, post.date, post.author_raw,
                                          post.description, post.cover.strip() or None)
        markdown = frontmatter + content_html + "\n"
        result = validate_post(filename, markdown, require_translated=False)
        if not result.valid:
            raise ValueError(". ".join(issue.message for issue in result.issues))
        output = Path(self.output_root)
        output.mkdir(parents=True, exist_ok=True)
        atomic_write(output / filename, markdown.encode("utf-8"))
        self.new_posts_count += 1
        self.updated_authors.add(post.author_raw)

    def run(self):
        if self.updates_dir != os.path.join(self.base_dir, "updates"):
            return self._run()
        original_cache = self.updates_dir
        with tempfile.TemporaryDirectory(prefix="blog_spider_images_") as cache:
            self.updates_dir = cache
            try:
                return self._run()
            finally:
                self.updates_dir = original_cache

    def _run(self):
        self.failed_posts = []
        self.new_posts_count = 0
        self.updated_authors.clear()
        self.uploaded_resources.clear()
        self.uploaded_urls.clear()
        latest = Path(self.latest_file)
        last_hash = latest.read_text(encoding="utf-8").strip() if latest.is_file() else ""
        output = Path(self.output_root)
        output.mkdir(parents=True, exist_ok=True)
        authors_file = Path(self.base_dir) / "authors.txt"
        authors_file.unlink(missing_ok=True)
        print(f"[INFO] Scraping 22/7 blogs into R2 prefix {self.storage.root_folder_path}")
        new_latest = None
        seen = set()
        page = 0
        while True:
            try:
                posts = self.parse_list_page(page)
            except Exception as error:
                self.failed_posts.append((None, f"page {page}", str(error)))
                tqdm.write(f"[ERROR] List page {page}: {error}")
                break
            if not posts:
                break
            reached_latest = False
            page_has_new_ids = False
            for post in tqdm(posts, desc=f"Page {page}", unit="post"):
                post_id = post.get_id()
                if post_id == last_hash:
                    reached_latest = True
                    break
                if post_id in seen:
                    continue
                seen.add(post_id)
                page_has_new_ids = True
                new_latest = new_latest or post_id
                try:
                    self.save_markdown(post, self.process_content(post))
                except Exception as error:
                    self.failed_posts.append((post_id, post.title, str(error)))
                    tqdm.write(f"[ERROR] {post_id} {post.title}: {error}")
            if reached_latest:
                break
            if not page_has_new_ids:
                self.failed_posts.append((None, f"page {page}", "Official list repeated without new IDs"))
                tqdm.write(f"[ERROR] Official list repeated on page {page}")
                break
            page += 1
        if self.updated_authors:
            atomic_write(authors_file, ", ".join(sorted(self.updated_authors)).encode("utf-8"))
        if new_latest and not self.failed_posts:
            atomic_write(latest, new_latest.encode("ascii"))
        print(f"[INFO] Scrape results: {self.new_posts_count} succeeded, {len(self.failed_posts)} failed")
        return int(bool(self.failed_posts))


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    raise SystemExit(BlogScraper().run())
