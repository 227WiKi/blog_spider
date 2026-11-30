"""Translate new blog posts with Gemini, preserving the original source."""
from __future__ import annotations

import argparse
import inspect
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from members import MEMBER_NAMES_MARKER, member_name_lines, resolve_member
from post_contract import (
    LANGUAGE_CLASSES, PLACEHOLDER, VOID_TAGS, assemble_bilingual_body, atomic_write, author_names,
    extract_image_urls_from_html_or_markdown, find_dangerous_html, has_visible_content,
    html_structure, read_frontmatter, split_frontmatter, update_frontmatter_translated, validate_post,
)

DEFAULT_MODEL_NAME = "gemini-4-hydrogen"
MODEL_NAME = os.getenv("GEMINI_MODEL", DEFAULT_MODEL_NAME)
DEFAULT_PROMPT_PATH = Path(__file__).parent / "prompts" / "translate_ja_zh.md"
MAX_WORKERS = 1
MAX_RETRIES = 5
EMOJI = re.compile(
    r"[0-9#*]\ufe0f?\u20e3|[\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\U0001f000-\U0001faff]"
    r"[\ufe0e\ufe0f\U0001f3fb-\U0001f3ff]*"
)
KAOMOJI = re.compile(r"[（(][^()（）\n]{1,45}[）)]")
WORD_RUN = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u3400-\u9fff]{2}")
WEB_LINK = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)
_client = None


def get_client():
    global _client
    if _client is None:
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY environment variable not set")
        from google import genai
        _client = genai.Client(api_key=api_key)
    return _client


def load_system_prompt(prompt_path=None):
    prompt = Path(prompt_path or os.getenv("TRANSLATION_PROMPT_FILE") or DEFAULT_PROMPT_PATH).read_text(encoding="utf-8")
    if not prompt.strip():
        raise ValueError("Translation prompt is empty")
    return prompt.replace(MEMBER_NAMES_MARKER, member_name_lines())


SYSTEM_PROMPT = load_system_prompt(DEFAULT_PROMPT_PATH)


def check_is_translated(fm_content):
    return bool(re.search(r'''^translated:[ \t]*(?:true|"true"|'true')[ \t]*(?:#[^\r\n]*)?\r?$''', fm_content, re.M | re.I))


def add_translated_tag(fm_content, translation_model=None):
    return update_frontmatter_translated(fm_content, translation_model=translation_model)


def has_translatable_content(body_chunk):
    return has_visible_content(body_chunk)


def extract_author_context(fm_chunk):
    try:
        names = author_names(read_frontmatter(fm_chunk))
        member = next((member for name in names if (member := resolve_member(name))), None)
    except (ValueError, yaml.YAMLError):
        member = None
    return f"作者：{member.name_ja}（22/7 {member.generation}期生）" if member else None


def _effective_model_name(model_name=None):
    for configured in (model_name, os.getenv("GEMINI_MODEL"), MODEL_NAME):
        if configured and configured.strip():
            return configured.strip()
    return DEFAULT_MODEL_NAME


def generate_translation(body_chunk, *, model_name=None, system_prompt=None, author_context=None):
    from google.genai import types

    config = types.GenerateContentConfig(
        system_instruction=system_prompt or load_system_prompt(),
        safety_settings=[types.SafetySetting(category=f"HARM_CATEGORY_{category}", threshold="BLOCK_NONE")
                         for category in ("HATE_SPEECH", "DANGEROUS_CONTENT", "SEXUALLY_EXPLICIT", "HARASSMENT")],
    )
    if os.getenv("GEMINI_TEMPERATURE"):
        config.temperature = float(os.environ["GEMINI_TEMPERATURE"])
    if os.getenv("GEMINI_THINKING_LEVEL"):
        config.thinking_config = types.ThinkingConfig(thinking_level=os.environ["GEMINI_THINKING_LEVEL"].upper())
    contents = "\n".join(filter(None, (author_context, "=== 待翻译原文 ===", body_chunk)))
    return get_client().models.generate_content(
        model=_effective_model_name(model_name), contents=contents, config=config,
    )


def clean_model_output(text):
    text = (text or "").strip()
    match = re.fullmatch(r"```(?:html|markdown)?[ \t]*\r?\n(.*?)\r?\n```", text, re.S | re.I)
    return match[1].strip() if match else text


def _visible_text(fragment):
    return BeautifulSoup(fragment, "html.parser").get_text("\n")


def _kaomoji(text):
    # Typographic faces have symbols but no run of Japanese or Chinese words, so
    # translated asides such as （たのしかった〜） and parenthesized URLs are left out.
    return [match[0] for match in KAOMOJI.finditer(text)
            if re.search(r"[^\w\s.,，。?!？！:：'\"-]", match[0][1:-1])
            and not WORD_RUN.search(match[0])
            and not WEB_LINK.search(match[0])]


def _keeps_in_order(items, text):
    position = 0
    for item in items:
        position = text.find(item, position)
        if position < 0:
            return False
        position += len(item)
    return True


def _visible_links(text):
    links = []
    for raw in WEB_LINK.findall(text):
        url = raw.rstrip(".,;:!?'")
        while (url.endswith(")") and url.count(")") > url.count("(")) or (
            url.endswith("]") and url.count("]") > url.count("[")
        ):
            url = url[:-1].rstrip(".,;:!?'")
        links.append(url)
    return links


def _split_br_events(events):
    non_br = []
    br_contexts = []
    stack = []
    for event in events:
        if event[:2] == ("start", "br"):
            br_contexts.append((stack[-1] if stack else None, event[2]))
        else:
            non_br.append(event)
            if event[0] == "start" and event[1] not in VOID_TAGS:
                stack.append(event[1])
            elif event[0] == "end" and stack and stack[-1] == event[1]:
                stack.pop()
    return non_br, br_contexts


def _structure_compatible(original_events, translated_events):
    orig_non_br, orig_br = _split_br_events(original_events)
    trans_non_br, trans_br = _split_br_events(translated_events)
    if orig_non_br != trans_non_br:
        return False
    if not orig_br:
        return not trans_br
    orig_br_contexts = set(orig_br)
    if not trans_br or any(ctx not in orig_br_contexts for ctx in trans_br):
        return False
    min_br = max(1, len(orig_br) // 2)
    max_br = max(len(orig_br) + 4, (len(orig_br) * 3) // 2)
    return min_br <= len(trans_br) <= max_br


def validate_translation_output(original_body, translated_html):
    issues = []
    if not has_visible_content(translated_html):
        issues.append("Translation has no visible content")
    if re.search(r"{%|%}|^```", translated_html, re.M):
        issues.append("Unexpected template tag or code fence")
    if PLACEHOLDER in translated_html or BeautifulSoup(translated_html, "html.parser").find(class_=list(LANGUAGE_CLASSES)):
        issues.append("Unexpected language wrapper or image placeholder")
    issues.extend(find_dangerous_html(translated_html))
    original = html_structure(original_body)
    translated = html_structure(translated_html)
    issues.extend(translated.errors)
    if not _structure_compatible(original.events, translated.events):
        issues.append("HTML structure or attributes changed")
    if extract_image_urls_from_html_or_markdown(original_body) != extract_image_urls_from_html_or_markdown(translated_html):
        issues.append("Image URLs or their order changed")
    original_text, translated_text = _visible_text(original_body), _visible_text(translated_html)
    if _visible_links(original_text) != _visible_links(translated_text):
        issues.append("Visible link destinations changed")
    if EMOJI.findall(original_text) != EMOJI.findall(translated_text) or not _keeps_in_order(_kaomoji(original_text), translated_text):
        issues.append("Emoji or kaomoji changed")
    return not issues, issues


def process_single_file(filepath, *, model_name=None, system_prompt=None, dry_run=False):
    path = Path(filepath)
    try:
        if path.is_symlink():
            raise ValueError("Expected a regular Markdown file")
        original_bytes = path.read_bytes()
        frontmatter, body = split_frontmatter(original_bytes.decode("utf-8"))
        if check_is_translated(frontmatter) or BeautifulSoup(body, "html.parser").find(class_=LANGUAGE_CLASSES[2]):
            return "[SKIP] Already translated"
        if not has_visible_content(body):
            return "[SKIP] No text or image in body"
        metadata = read_frontmatter(frontmatter)
        strict = "author" in metadata
        contract = validate_post(path.name, original_bytes.decode("utf-8"), require_translated=False, strict_new=strict)
        if not contract.valid:
            return "[ABORT] Invalid source. " + ". ".join(issue.message for issue in contract.issues)
        used_model = None
        if not _visible_text(body).strip() and extract_image_urls_from_html_or_markdown(body):
            translated_html = body
        else:
            if dry_run:
                return "[SKIP] Pending translation (dry run)"
            used_model = _effective_model_name(model_name)
            options = {"model_name": used_model, "system_prompt": system_prompt,
                       "author_context": extract_author_context(frontmatter)}
            parameters = inspect.signature(generate_translation).parameters
            options = {key: value for key, value in options.items() if value is not None and key in parameters}
            for attempt in range(1, MAX_RETRIES + 1):
                delay = min(2 * attempt, 10)
                try:
                    response = generate_translation(body, **options)
                    candidates = getattr(response, "candidates", None)
                    finish = getattr(candidates[0], "finish_reason", None) if candidates else None
                    if finish and str(finish).split(".")[-1] != "STOP":
                        raise ValueError(f"Unfinished response ({finish})")
                    translated_html = clean_model_output(response.text)
                    valid, issues = validate_translation_output(body, translated_html)
                    if valid:
                        break
                    reason = ". ".join(issues)
                except Exception as error:
                    code = getattr(error, "code", None)
                    reason = f"{type(error).__name__}" + (f" (HTTP {code})" if code else "")
                    if code in {400, 401, 403, 404}:
                        return f"[ABORT] Gemini request rejected. {reason}"
                    if code == 429 or "RESOURCE_EXHAUSTED" in str(error):
                        delay = 30
                print(f"[WARN] {path.name} attempt {attempt}/{MAX_RETRIES}: {reason}")
                if attempt < MAX_RETRIES:
                    time.sleep(delay)
            else:
                return f"[ABORT] Translation failed after {MAX_RETRIES} attempts. {reason}"
        if dry_run:
            return "[SKIP] Pending translation (dry run)"
        final = add_translated_tag(frontmatter, translation_model=used_model) + assemble_bilingual_body(body, translated_html)
        checked = validate_post(path.name, final, require_translated=True, strict_new=strict)
        if not checked.valid:
            return "[ABORT] Bilingual contract failed. " + ". ".join(issue.message for issue in checked.issues)
        if path.read_bytes() != original_bytes:
            return "[ABORT] Source changed during translation"
        atomic_write(path, final.encode("utf-8"))
        return None
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as error:
        return f"[ERROR] {error}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--posts-dir", type=Path)
    sources.add_argument("--files", nargs="+", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--prompt-file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-workers", type=int, default=MAX_WORKERS)
    args = parser.parse_args(argv)
    load_dotenv()
    if args.max_workers < 1 or (args.posts_dir is not None and not args.posts_dir.is_dir()):
        parser.error("Expected a valid posts directory and positive worker count")
    paths = args.files or sorted(args.posts_dir.glob("*.md"))
    paths = list(dict.fromkeys(paths))
    try:
        prompt = load_system_prompt(args.prompt_file)
    except (OSError, ValueError) as error:
        print(f"[ERROR] {error}")
        return 1
    model = _effective_model_name(args.model)
    print(f"[INFO] Scanning {len(paths)} posts with {model}")

    def process(path):
        return process_single_file(path, model_name=model, system_prompt=prompt, dry_run=args.dry_run)

    counts = {"translated": 0, "skipped": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=args.max_workers) as pool:
        for path, result in zip(paths, pool.map(process, paths)):
            if result is None:
                counts["translated"] += 1
                print(f"[OK] {path.name}")
            elif result.startswith("[SKIP]"):
                counts["skipped"] += 1
            else:
                counts["failed"] += 1
                print(f"{path.name} {result}")
    print("[INFO] " + ", ".join(f"{value} {key}" for key, value in counts.items()))
    return int(bool(counts["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
