import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from blog_resource_urls import (
    DEFAULT_BLOG_RESOURCE_BASE_URL,
    LEGACY_R2_BLOG_RESOURCE_BASE_URL,
    build_blog_resource_url,
    encode_blog_resource_path,
    extract_r2_blog_relative_path,
    migrate_legacy_blog_resource_url,
    migrate_r2_blog_resource_url,
    parse_blog_resource_url,
    r2_blog_prefix,
    source_filename,
)
from migrate_legacy_blog_urls import migrate_paths, transform_text
import migrate_r2_to_b2_urls


class BlogResourceUrlTests(unittest.TestCase):
    def test_builds_public_url_from_relative_path(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(DEFAULT_BLOG_RESOURCE_BASE_URL, "https://blog-res.227wiki.eu.org")
            self.assertEqual(LEGACY_R2_BLOG_RESOURCE_BASE_URL, "https://res.227wiki.eu.org/archive/blog")
            self.assertEqual(
                build_blog_resource_url("iko/S__34037763.jpg"),
                "https://blog-res.227wiki.eu.org/iko/S__34037763.jpg",
            )

    def test_migrates_alist_prefix_and_preserves_suffix(self):
        old_url = (
            "https://files.227wiki.eu.org/d/Backup/Blog/minami/"
            "_%E5%8D%97%E3%83%96%E3%83%AD%E3%82%B0%20%282%29.jpg"
            "?download=1#photo"
        )
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                migrate_legacy_blog_resource_url(old_url),
                "https://blog-res.227wiki.eu.org/minami/"
                "_%E5%8D%97%E3%83%96%E3%83%AD%E3%82%B0%20%282%29.jpg"
                "?download=1#photo",
            )

    def test_rejects_non_blog_and_known_malformed_values(self):
        self.assertIsNone(
            migrate_legacy_blog_resource_url(
                "https://files.227wiki.eu.org/d/Backup/Instagram/user/photo.jpg"
            )
        )
        self.assertIsNone(
            migrate_legacy_blog_resource_url(
                "https://files.227wiki.eu.org/d/Backup/Blog/nao/"
                "blog.nanabunnonijyuuni.com"
            )
        )

    def test_source_filename_decodes_only_the_url_path_segment(self):
        self.assertEqual(
            source_filename("https://example.com/%E5%86%99%E7%9C%9F%20(2).jpg?v=1"),
            "写真 (2).jpg",
        )
        self.assertIsNone(source_filename("data:image/gif;base64,AAAA"))

    def test_encodes_original_filename_for_public_url(self):
        self.assertEqual(
            encode_blog_resource_path("iko", "写真 (2).jpg"),
            "iko/%E5%86%99%E7%9C%9F%20%282%29.jpg",
        )

    def test_public_url_resolves_exact_decoded_key(self):
        with patch.dict(os.environ, {}, clear=True):
            url = "https://BLOG-RES.227wiki.eu.org/iko/%E5%86%99%E7%9C%9F%20%282%29.jpg?v=1#photo"
            result = parse_blog_resource_url(url)
            self.assertIsNotNone(result)
            self.assertEqual(result.object_key, "iko/写真 (2).jpg")
            self.assertEqual((result.author, result.filename), ("iko", "写真 (2).jpg"))
            self.assertEqual((result.query, result.fragment), ("v=1", "photo"))

            simple = parse_blog_resource_url("https://blog-res.227wiki.eu.org/mao/foo.jpg")
            self.assertIsNotNone(simple)
            self.assertEqual(simple.object_key, "mao/foo.jpg")

            legacy = parse_blog_resource_url(
                "https://RES.227wiki.eu.org/archive/blog/iko/%E5%86%99%E7%9C%9F%20%282%29.jpg?v=1#photo",
                LEGACY_R2_BLOG_RESOURCE_BASE_URL,
                "archive/blog",
            )
            self.assertIsNotNone(legacy)
            self.assertEqual(legacy.object_key, "archive/blog/iko/写真 (2).jpg")

            override = parse_blog_resource_url("https://cdn.test/blog/iko/file.jpg", "https://cdn.test/blog", "photos")
            self.assertEqual(override.object_key, "photos/iko/file.jpg")

            for bad_url in (
                "https://cdn.test/blog/iko/file.jpg",
                "https://res.227wiki.eu.org/archive/blog/iko/file.jpg",
                "https://blog-res.227wiki.eu.org/iko/%2e%2e",
                "https://blog-res.227wiki.eu.org/iko/a%2fb.jpg",
                "https://blog-res.227wiki.eu.org/iko/a%ZZ.jpg",
            ):
                self.assertIsNone(parse_blog_resource_url(bad_url))

    def test_r2_blog_prefix_precedence(self):
        cases = [
            ({}, ""),
            ({"B2_PREFIX": "custom/path"}, "custom/path"),
            ({"B2_PREFIX": "", "R2_BLOG_PREFIX": "archive/blog"}, ""),
            ({"R2_BLOG_PREFIX": "archive/blog"}, "archive/blog"),
            ({"B2_BUCKET_NAME": "227wiki-blog", "R2_BLOG_PREFIX": "archive/blog"}, ""),
            ({"B2_BUCKET_NAME": "227wiki-blog", "B2_PREFIX": "media"}, "media"),
            ({"R2_ACCOUNT_ID": "acct"}, "archive/blog"),
            ({"R2_ACCOUNT_ID": "acct", "B2_PREFIX": ""}, "archive/blog"),
            ({"R2_ACCOUNT_ID": "acct", "R2_BLOG_PREFIX": "custom/r2"}, "custom/r2"),
        ]
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(r2_blog_prefix(), expected)

    def test_extract_and_migrate_r2_blog_resource_url(self):
        old_url = (
            "https://res.227wiki.eu.org/archive/blog/minami/"
            "_%E5%8D%97%E3%83%96%E3%83%AD%E3%82%B0%20%282%29.jpg"
            "?v=2#img"
        )
        self.assertEqual(
            extract_r2_blog_relative_path(old_url),
            "minami/_%E5%8D%97%E3%83%96%E3%83%AD%E3%82%B0%20%282%29.jpg",
        )
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                migrate_r2_blog_resource_url(old_url),
                "https://blog-res.227wiki.eu.org/minami/"
                "_%E5%8D%97%E3%83%96%E3%83%AD%E3%82%B0%20%282%29.jpg"
                "?v=2#img",
            )

        # Custom base URLs are respected.
        self.assertEqual(
            migrate_r2_blog_resource_url(
                "https://old.example/blog/mao/pic.png?x=1",
                old_base_url="https://old.example/blog",
                new_base_url="https://new.example/media",
            ),
            "https://new.example/media/mao/pic.png?x=1",
        )

        # Rejects malformed, non-blog, already-migrated, and legacy AList URLs.
        for rejected in (
            "https://res.227wiki.eu.org/archive/other/mao/pic.jpg",
            "https://res.227wiki.eu.org/archive/blog/nao/blog.nanabunnonijyuuni.com",
            "https://res.227wiki.eu.org/archive/blog/nao/data:image/png;base64,AAAA",
            "https://res.227wiki.eu.org/archive/blog/mao/%2e%2e",
            "https://res.227wiki.eu.org/archive/blog/mao/bad%ZZ.jpg",
            "https://blog-res.227wiki.eu.org/mao/pic.jpg",
            "https://files.227wiki.eu.org/d/Backup/Blog/nao/blog.nanabunnonijyuuni.com",
        ):
            with self.subTest(rejected=rejected):
                self.assertIsNone(extract_r2_blog_relative_path(rejected))
                self.assertIsNone(migrate_r2_blog_resource_url(rejected))

    def test_base_url_can_be_overridden_once(self):
        with patch.dict(os.environ, {"BLOG_RESOURCE_BASE_URL": "https://cdn.test/blog/"}):
            self.assertEqual(
                build_blog_resource_url("iko/file.jpg"),
                "https://cdn.test/blog/iko/file.jpg",
            )


class MigrationTests(unittest.TestCase):
    def test_transform_is_scoped_and_idempotent(self):
        original = "\n".join(
            [
                "https://files.227wiki.eu.org/d/Backup/Blog/iko/file.jpg",
                "https://files.227wiki.eu.org/d/Backup/Instagram/iko/file.jpg",
                "https://blog-res.227wiki.eu.org/iko/already.jpg",
            ]
        )
        with patch.dict(os.environ, {}, clear=True):
            migrated, mappings, unrecognized = transform_text(original)
            self.assertIn(
                "https://blog-res.227wiki.eu.org/iko/file.jpg", migrated
            )
            self.assertIn("/d/Backup/Instagram/", migrated)
            self.assertEqual(len(mappings), 1)
            self.assertEqual(unrecognized, [])

            migrated_again, mappings_again, _ = transform_text(migrated)
            self.assertEqual(migrated_again, migrated)
            self.assertEqual(mappings_again, [])

    def test_default_migration_is_dry_run(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "post.md"
            old = "https://files.227wiki.eu.org/d/Backup/Blog/iko/file.jpg"
            path.write_text(old, encoding="utf-8")
            changed, mappings, _ = migrate_paths([path])
            self.assertEqual(changed, [path])
            self.assertEqual(len(mappings), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), old)


class R2ToB2MigrationTests(unittest.TestCase):
    def test_transform_rewrites_r2_preserves_encoding_and_ignores_malformed_and_alist(self):
        original = "\n".join(
            [
                '<img src="https://res.227wiki.eu.org/archive/blog/mao/%E5%86%99%E7%9C%9F%20%282%29.jpg?v=1#top"/>',
                'cover: "https://res.227wiki.eu.org/archive/blog/iko/S__34037763.jpg"',
                "https://res.227wiki.eu.org/archive/blog/nao/blog.nanabunnonijyuuni.com",
                "https://res.227wiki.eu.org/archive/blog/nao/img;base64,AAAA",
                "https://files.227wiki.eu.org/d/Backup/Blog/nao/blog.nanabunnonijyuuni.com",
                "https://files.227wiki.eu.org/d/Backup/Blog/iko/old.jpg",
                "https://blog-res.227wiki.eu.org/mao/already-b2.jpg",
            ]
        )
        migrated, mappings, unrecognized = migrate_r2_to_b2_urls.transform_text(original)
        self.assertIn(
            '<img src="https://blog-res.227wiki.eu.org/mao/%E5%86%99%E7%9C%9F%20%282%29.jpg?v=1#top"/>',
            migrated,
        )
        self.assertIn('cover: "https://blog-res.227wiki.eu.org/iko/S__34037763.jpg"', migrated)
        # Malformed R2 URLs and legacy AList URLs remain untouched.
        self.assertIn("https://res.227wiki.eu.org/archive/blog/nao/blog.nanabunnonijyuuni.com", migrated)
        self.assertIn("https://res.227wiki.eu.org/archive/blog/nao/img;base64,AAAA", migrated)
        self.assertIn("https://files.227wiki.eu.org/d/Backup/Blog/nao/blog.nanabunnonijyuuni.com", migrated)
        self.assertIn("https://files.227wiki.eu.org/d/Backup/Blog/iko/old.jpg", migrated)
        self.assertEqual(len(mappings), 2)
        self.assertEqual(
            unrecognized,
            [
                "https://res.227wiki.eu.org/archive/blog/nao/blog.nanabunnonijyuuni.com",
                "https://res.227wiki.eu.org/archive/blog/nao/img;base64,AAAA",
            ],
        )

        # Idempotent on second pass.
        migrated_again, mappings_again, unrecognized_again = migrate_r2_to_b2_urls.transform_text(migrated)
        self.assertEqual(migrated_again, migrated)
        self.assertEqual(mappings_again, [])
        self.assertEqual(unrecognized_again, unrecognized)

    def test_dry_run_write_and_directory_filtering(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            post = root / "post.md"
            config = root / "_config.yml"
            ignored_ext = root / "notes.txt"
            ignored_dirs = [
                root / ".git" / "config.yml",
                root / "node_modules" / "pkg" / "data.json",
                root / ".venv" / "meta.yaml",
            ]
            old_r2 = "https://res.227wiki.eu.org/archive/blog/mao/pic.jpg?v=1#f"
            expected_b2 = "https://blog-res.227wiki.eu.org/mao/pic.jpg?v=1#f"
            malformed_alist = "https://files.227wiki.eu.org/d/Backup/Blog/nao/blog.nanabunnonijyuuni.com"

            post.write_text(f"{old_r2}\n{malformed_alist}\n", encoding="utf-8")
            config.write_text(f"cover: {old_r2}\n", encoding="utf-8")
            ignored_ext.write_text(old_r2, encoding="utf-8")
            for skipped in ignored_dirs:
                skipped.parent.mkdir(parents=True, exist_ok=True)
                skipped.write_text(old_r2, encoding="utf-8")

            # Dry-run by default via CLI main().
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                migrate_r2_to_b2_urls.main([str(root)])
            output = out.getvalue()
            self.assertIn("DRY-RUN", output)
            self.assertIn("Matched URL occurrences: 2", output)
            self.assertIn("Unique recognized URLs: 1", output)
            self.assertIn("Files that would change: 2", output)
            self.assertEqual(post.read_text(encoding="utf-8"), f"{old_r2}\n{malformed_alist}\n")
            self.assertEqual(config.read_text(encoding="utf-8"), f"cover: {old_r2}\n")

            # --write applies only to scanned suffixes outside skipped dirs.
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                migrate_r2_to_b2_urls.main(["--write", str(root)])
            self.assertIn("Mode: WRITE", out.getvalue())
            self.assertEqual(post.read_text(encoding="utf-8"), f"{expected_b2}\n{malformed_alist}\n")
            self.assertEqual(config.read_text(encoding="utf-8"), f"cover: {expected_b2}\n")
            self.assertEqual(ignored_ext.read_text(encoding="utf-8"), old_r2)
            for skipped in ignored_dirs:
                self.assertEqual(skipped.read_text(encoding="utf-8"), old_r2)

    def test_cli_custom_base_urls(self):
        with tempfile.TemporaryDirectory() as directory:
            html = Path(directory) / "index.html"
            html.write_text('<img src="https://old.test/prefix/mao/a.png?k=1#h"/>', encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                migrate_r2_to_b2_urls.main([
                    "--write",
                    "--old-base-url", "https://old.test/prefix",
                    "--new-base-url", "https://new.test/cdn",
                    str(html),
                ])
            self.assertEqual(html.read_text(encoding="utf-8"), '<img src="https://new.test/cdn/mao/a.png?k=1#h"/>')


if __name__ == "__main__":
    unittest.main()
