"""Serialize and validate the Markdown produced for Hexo and the Wiki."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from datetime import date
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

import yaml
from bs4 import BeautifulSoup, Comment, Tag

from blog_resource_urls import parse_blog_resource_url
from members import CANONICAL_JA_NAMES, canonical_author_name

POST_FILE = re.compile(r"[0-9a-f]{32}\.md")
FRONTMATTER = re.compile(r"^\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|$)", re.M | re.S)
RAW_TAG = re.compile(r"{%\s*(?:raw|endraw)\s*%}")
LANGUAGE_CLASSES = ("article-content-container", "article-original-jp", "article-translated-cn")
PLACEHOLDER = "nananiji-img-placeholder"
BLOCKED_TAGS = {"script", "style", "iframe", "object", "embed", "svg", "audio", "video", "form", "noscript", "template", "math", "textarea", "button", "input", "select"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
REFERENCE_DEF = re.compile(r'^ {0,3}\[([^\]\n]+)\]:[ \t]*(?:<([^>\n]+)>|(\S+))', re.M)
IMAGE_START = re.compile(r'(?<!\\)!\[((?:\\.|[^\]\\])*)\]')
URL_ATTRIBUTES = {"href", "src", "srcset", "action", "formaction", "poster", "xlink:href"}


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, (str, int, float, bool, type(None), date)) or key in keys:
                raise yaml.YAMLError(f"Duplicate or invalid YAML key at line {key_node.start_mark.line + 1}")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


# The Wiki uses YAML 1.2 core resolution, which leaves calendar dates as strings.
UniqueLoader.add_constructor("tag:yaml.org,2002:timestamp", yaml.SafeLoader.construct_scalar)


def split_frontmatter(content):
    """Split at the opening frontmatter block while retaining the source bytes as text."""
    match = FRONTMATTER.match(content)
    return (match[0], content[match.end():]) if match else ("", content)


def read_frontmatter(frontmatter):
    match = FRONTMATTER.match(frontmatter)
    if not match:
        raise ValueError("Missing frontmatter delimiters")
    data = yaml.load(match[1], Loader=UniqueLoader)
    if not isinstance(data, dict):
        raise ValueError("Frontmatter must be a YAML mapping")
    return data


def is_valid_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def yaml_quote_string(value):
    quoted = json.dumps(value, ensure_ascii=False)
    return re.sub(r"[\x7f-\x9f\u2028\u2029\ufeff]", lambda match: f"\\u{ord(match[0]):04x}", quoted)


def _translation_model_line(model):
    if not isinstance(model, str) or not model.strip():
        raise ValueError("translation_model must be a non-empty string")
    return f"translation_model: {yaml_quote_string(model.strip())}"


def serialize_frontmatter(title, date, author, description="", cover=None, translated=False, base_url=None, *,
                          translation_model=None):
    author = canonical_author_name(author)
    if not author or not is_valid_date(date):
        raise ValueError("Expected a canonical member and a valid YYYY-MM-DD date")
    if not isinstance(title, str) or not isinstance(description, str):
        raise ValueError("Title and description must be strings")
    if cover and not parse_blog_resource_url(cover, base_url=base_url):
        raise ValueError("Cover must be an absolute blog resource URL")
    lines = ["---", f"title: {yaml_quote_string(title)}", f"date: {date}", f"author: {author}",
             f"tags: {author}", "categories:", "  - 成员博客", f"  - {author}"]
    if description:
        lines.append(f"description: {yaml_quote_string(description)}")
    if cover:
        lines.append(f"cover: {yaml_quote_string(cover)}")
    if translated:
        lines.append("translated: true")
    if translation_model is not None:
        if translated is not True:
            raise ValueError("translation_model requires translated: true")
        lines.append(_translation_model_line(translation_model))
    return "\n".join([*lines, "---", ""])


def update_frontmatter_translated(frontmatter, translation_model=None):
    match = FRONTMATTER.match(frontmatter)
    if not match:
        raise ValueError("Missing frontmatter delimiters")
    newline = "\r\n" if "\r\n" in frontmatter else "\n"
    yaml_text, count = re.subn(r"^translated:[^\r\n]*", "translated: true", match[1], flags=re.M)
    if not count:
        yaml_text += "translated: true" + newline
    if translation_model is not None:
        model_line = _translation_model_line(translation_model)
        yaml_text, count = re.subn(r"^translation_model:[^\r\n]*", lambda _: model_line, yaml_text, flags=re.M)
        if not count:
            yaml_text += model_line + newline
    return frontmatter[:match.start(1)] + yaml_text + frontmatter[match.end(1):]


def assemble_bilingual_body(original_html, translated_html):
    separator = "" if original_html.endswith("\n") else "\n"
    return (
        '<div class="article-content-container">\n'
        '    <div class="article-original-jp">\n'
        f'{original_html}{separator}'
        '    </div>\n'
        '    <div class="article-translated-cn" style="display:none;">\n'
        f'{{% raw %}}\n{translated_html}\n{{% endraw %}}\n'
        '    </div>\n'
        '</div>\n'
    )


def atomic_write(path, data):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        if path.is_file():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def image_tag_urls(tag):
    urls = [tag["src"]] if tag.get("src") else []
    if tag.get("srcset"):
        # Each candidate ends at a separator after its optional width/density.
        for candidate in re.finditer(r"(?:^|,)\s*((?:data:[^\s]+|[^\s,]+))(?:\s+[^,]+)?", tag["srcset"]):
            urls.append(candidate[1].rstrip(","))
    return urls


def _markdown_destination(text, start):
    tail = text[start:].lstrip(" \t\r\n")
    if tail.startswith("<"):
        end = tail.find(">")
        return tail[1:end] if end > 1 and re.match(r'^[ \t]*(?:[\'"(]|\))', tail[end + 1:]) else None
    depth = 0
    for index, char in enumerate(tail):
        if index and tail[index - 1] == "\\":
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return tail[:index]
            depth -= 1
        elif char.isspace():
            return tail[:index] if depth == 0 and re.match(r'^\s+(?:[\'"(]|\))', tail[index:]) else None
    return None


def _reference_label(label):
    return " ".join(label.split()).casefold()


def markdown_images(text, definitions):
    for match in IMAGE_START.finditer(text):
        tail = text[match.end():]
        if tail.startswith("("):
            url = _markdown_destination(text, match.end() + 1)
        else:
            reference = re.match(r"\[([^\]\n]*)\]", tail)
            url = definitions.get(_reference_label(reference[1] if reference and reference[1] else match[1]))
        if url:
            yield unescape(re.sub(r"\\([()<>])", r"\1", url))


def image_references(fragment):
    """Yield (URL, location) for image references in source order."""
    definitions = {_reference_label(m[1]): m[2] or m[3] for m in REFERENCE_DEF.finditer(fragment)}
    # Protect Markdown angle-delimited destinations from the HTML tokenizer.
    html_source = re.sub(r"(!\[(?:\\.|[^\]\\])*\]\([ \t]*)<([^<>\r\n]+)>", r"\1&lt;\2&gt;", fragment)
    soup = BeautifulSoup(html_source, "html.parser")
    for node in soup.descendants:
        if isinstance(node, Tag):
            if node.name not in {"img", "source"}:
                continue
            if node.name == "source" and not node.find_parent("picture"):
                continue
            location = "body_html"
            for css, name in zip(LANGUAGE_CLASSES[1:], ("original_html", "translated_html")):
                if node.find_parent(class_=css):
                    location = name
                    break
            for url in image_tag_urls(node):
                yield url, location
        elif not isinstance(node, Comment) and not node.find_parent(["script", "style", "code", "pre", "textarea"]):
            for url in markdown_images(str(node), definitions):
                yield url, "markdown"


def extract_image_urls_from_html_or_markdown(fragment):
    return [url for url, _ in image_references(fragment)]


def has_visible_content(fragment):
    soup = BeautifulSoup(RAW_TAG.sub("", fragment), "html.parser")
    for tag in soup.find_all(list(BLOCKED_TAGS)):
        tag.decompose()
    return bool(re.sub(r"[\s\u200b-\u200f\ufeff]", "", soup.get_text()) or
                extract_image_urls_from_html_or_markdown(str(soup)))


def find_dangerous_html(fragment):
    issues = []
    for tag in BeautifulSoup(fragment, "html.parser").find_all(True):
        if tag.name in BLOCKED_TAGS:
            issues.append(f"Disallowed tag <{tag.name}>")
        for key, value in tag.attrs.items():
            if key.startswith("on") or key == "srcdoc":
                issues.append(f"Disallowed attribute {key}")
            if key in URL_ATTRIBUTES and isinstance(value, str):
                url = re.sub(r"[\x00-\x20]", "", unescape(value)).lower()
                if re.search(r"(?:^|,)(?:javascript:|vbscript:|data:text/html)", url):
                    issues.append(f"Unsafe URL in {key}")
    return issues


class _HtmlStructure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.events = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        self.events.append(("start", tag, tuple(sorted(attrs, key=lambda attr: attr[0]))))
        if len({name for name, _ in attrs}) != len(attrs):
            self.errors.append(f"Duplicate attribute on <{tag}>")
        if tag == "a" and tag in self.stack:
            self.errors.append("Nested link")
        if tag in {"p", "div", "ul", "ol", "blockquote", "h1", "h2", "h3", "table"} and "p" in self.stack:
            self.errors.append(f"<{tag}> inside <p>")
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.errors.append(f"Non-void tag <{tag}/> requires a closing tag")
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.events.append(("end", tag))
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"Unexpected closing tag </{tag}>")
        else:
            self.stack.pop()


def html_structure(fragment):
    parser = _HtmlStructure()
    parser.feed(fragment)
    parser.close()
    if parser.stack:
        parser.errors.append("Unclosed HTML tags: " + ", ".join(parser.stack))
    return parser


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    message: str


@dataclass(frozen=True)
class PostValidationResult:
    valid: bool
    issues: list[ValidationIssue]
    metadata: dict


def author_names(data):
    for field in ("author", "tags", "categories"):
        value = data.get(field)
        for candidate in value if isinstance(value, list) else [value]:
            if isinstance(candidate, str) and candidate.strip() and candidate.strip() != "成员博客":
                yield candidate.strip()


def _check_body(body, marked, strict_new, base_url, report):
    if not has_visible_content(body):
        report("empty-body", "Article has no visible text or images")
    for problem in find_dangerous_html(body) + html_structure(body).errors:
        report("invalid-html", problem)
    if PLACEHOLDER in body:
        report("placeholder", "Legacy image placeholder is present")
    soup = BeautifulSoup(body, "html.parser")
    containers, originals, translations = (soup.find_all(class_=css) for css in LANGUAGE_CLASSES)
    if marked or containers or originals or translations:
        if not marked or any(len(nodes) != 1 for nodes in (containers, originals, translations)):
            report("language-structure", "Expected one bilingual wrapper and both language sections")
        else:
            container, original, translated = containers[0], originals[0], translations[0]
            if (container.parent is not soup or any(node.name != "div" for node in (container, original, translated))
                    or list(container.find_all(recursive=False)) != [original, translated]
                    or list(soup.find_all(recursive=False)) != [container]):
                report("language-structure", "Both language sections must be direct children of the bilingual wrapper")
            if any(not has_visible_content(node.decode_contents()) for node in (original, translated)):
                report("language-content", "Both language sections must contain visible content")
            if (extract_image_urls_from_html_or_markdown(original.decode_contents()) !=
                    extract_image_urls_from_html_or_markdown(translated.decode_contents())):
                report("image-correspondence", "Images differ between the original and translation")
    if strict_new:
        for tag in soup.find_all("img"):
            if not image_tag_urls(tag):
                report("image-url", "Image tag has no resource URL")
        for url in extract_image_urls_from_html_or_markdown(body):
            if not parse_blog_resource_url(url, base_url=base_url):
                report("image-url", f"Image must be an absolute blog resource URL: {url}")


def validate_post(filename, content, *, require_translated=None, strict_new=True, base_url=None):
    issues = []

    def report(code, message):
        issues.append(ValidationIssue(code, message))

    if not POST_FILE.fullmatch(str(filename)):
        report("filename", "Expected a flat 32-digit lowercase hexadecimal Markdown filename")
    frontmatter, body = split_frontmatter(content)
    try:
        data = read_frontmatter(frontmatter)
    except (ValueError, yaml.YAMLError) as error:
        report("frontmatter", str(error))
        return PostValidationResult(False, issues, {})
    if not isinstance(data.get("title"), str):
        report("title", "Title must be a string")
    raw_date = data.get("date")
    if type(raw_date) is date and re.search(r"^date:[ \t]*[0-9]{4}-[0-9]{2}-[0-9]{2}[ \t]*\r?$", frontmatter, re.M):
        raw_date = raw_date.isoformat()
    if not is_valid_date(raw_date):
        report("date", "Date must be a valid YYYY-MM-DD")
    names = list(author_names(data))
    canonical = {canonical_author_name(name) for name in names}
    if not names or len(canonical) != 1 or None in canonical:
        report("author", "Author, tags and categories must identify one Wiki member")
    if strict_new:
        author = data.get("author")
        if (not isinstance(author, str) or author not in CANONICAL_JA_NAMES
                or data.get("tags") != author or data.get("categories") != ["成员博客", author]):
            report("author-fields", "Expected the canonical Japanese name in author, tags and categories")
        unexpected = set(data) - {
            "title", "date", "author", "tags", "categories", "description", "cover", "translated", "translation_model",
        }
        if unexpected:
            report("fields", "Unexpected frontmatter fields: " + ", ".join(map(str, unexpected)))
    if "description" in data and not isinstance(data["description"], str):
        report("description", "Description must be a string")
    cover = data.get("cover", "")
    if not isinstance(cover, str) or (cover and not parse_blog_resource_url(cover, base_url=base_url)):
        report("cover", "Cover must be an absolute blog resource URL")
    marked = data.get("translated", False)
    if type(marked) is not bool or (require_translated is not None and marked is not require_translated):
        report("translated", "Translation flag must be a boolean matching the expected state")
    if "translation_model" in data:
        model = data["translation_model"]
        if marked is not True or not isinstance(model, str) or not model.strip():
            report("translation-model", "translation_model must be a non-empty string on a translated post")
    _check_body(body, marked is True, strict_new, base_url, report)
    return PostValidationResult(not issues, issues, dict(data, date=raw_date))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--posts-dir", type=Path)
    sources.add_argument("--files", nargs="+", type=Path)
    states = parser.add_mutually_exclusive_group()
    states.add_argument("--require-translated", dest="required_state", action="store_const", const=True)
    states.add_argument("--require-untranslated", dest="required_state", action="store_const", const=False)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    paths = args.files or sorted(args.posts_dir.glob("*.md"))
    if not paths:
        parser.error("No Markdown files found")
    results = []
    for path in paths:
        try:
            result = validate_post(path.name, path.read_bytes().decode("utf-8"), require_translated=args.required_state)
        except (OSError, UnicodeError) as error:
            result = PostValidationResult(False, [ValidationIssue("read", str(error))], {})
        results.append(dict(asdict(result), path=str(path)))
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    else:
        for result in results:
            details = "; ".join(issue["message"] for issue in result["issues"])
            print(f"{'OK' if result['valid'] else 'FAIL'} {result['path']} {details}".rstrip())
    return 0 if all(result["valid"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
