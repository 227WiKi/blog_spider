import hashlib
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

from bs4 import BeautifulSoup
from PIL import Image

from blog_resource_urls import build_blog_resource_url, encode_blog_resource_path
from post_contract import read_frontmatter, split_frontmatter
from r2_client import R2Client, R2ObjectInfo, R2UploadResult
from scraper import BlogPost, BlogScraper
from test_r2_client import http_response, png_bytes


FILENAME = "_麻丘ブログ.jpg"
URLS = (f"https://example.com/first/{FILENAME}", f"https://example.com/second/{FILENAME}")


def other_image():
    output = BytesIO()
    Image.new("RGB", (4, 4), color="red").save(output, format="PNG")
    return output.getvalue()


def public_url(filename):
    return build_blog_resource_url(encode_blog_resource_path("mao", filename))


def r2_storage():
    storage = Mock(spec=R2Client)
    storage.build_object_key.side_effect = lambda author, filename: f"archive/blog/{author}/{filename}"
    return storage


class FakeStorage:
    root_folder_path = "archive/blog"

    def __init__(self):
        self.uploads = []

    def connect(self):
        return True

    def upload_file(self, local_path, remote_subfolder):
        self.uploads.append((Path(local_path), remote_subfolder))
        return True


class ScraperResourceTests(unittest.TestCase):
    def test_download_upload_and_url_generation_use_r2_path(self):
        storage = FakeStorage()
        scraper = BlogScraper(storage_client=storage)
        scraper.session.get = Mock(return_value=http_response(200, png_bytes()))

        with tempfile.TemporaryDirectory() as directory:
            scraper.updates_dir = directory
            public_url = scraper.handle_image(
                "https://example.com/S__34037763.jpg", "iko"
            )

            self.assertEqual(
                public_url,
                "https://blog-res.227wiki.eu.org/iko/S__34037763.jpg",
            )
            self.assertEqual(storage.uploads[0][1], "iko")
            self.assertEqual(storage.uploads[0][0].name, "S__34037763.jpg")

    def test_same_basename_keeps_original_or_gets_a_content_suffix(self):
        first = png_bytes()
        for second in (first, other_image()):
            with self.subTest(same_bytes=first == second), tempfile.TemporaryDirectory() as directory:
                storage = FakeStorage()
                scraper = BlogScraper(storage_client=storage)
                scraper.updates_dir = directory
                scraper.session.get = Mock(side_effect=[http_response(200, first), http_response(200, second)])
                expected = FILENAME if first == second else f"_麻丘ブログ-{hashlib.md5(second).hexdigest()[:8]}.jpg"
                self.assertEqual(scraper.handle_image(URLS[0], "mao"), public_url(FILENAME))
                self.assertEqual(scraper.handle_image(URLS[1], "mao"), public_url(expected))
                self.assertEqual(scraper.handle_image(URLS[1], "mao"), public_url(expected))
                self.assertEqual(scraper.session.get.call_count, 2)
                self.assertEqual([path.name for path, _ in storage.uploads], list(dict.fromkeys([FILENAME, expected])))
                self.assertEqual((Path(directory) / "mao" / FILENAME).read_bytes(), first)
                self.assertEqual((Path(directory) / "mao" / expected).read_bytes(), second)

    def test_remote_collision_and_creation_race_preserve_existing_bytes(self):
        original, second = png_bytes(), other_image()
        for race in (False, True):
            with self.subTest(race=race):
                storage = r2_storage()
                base = f"archive/blog/mao/{FILENAME}"
                digest = hashlib.md5(second).hexdigest()
                alternate = f"_麻丘ブログ-{digest[:8]}.jpg"
                target = f"archive/blog/mao/{alternate}"
                objects = {} if race else {base: original}

                def head(key):
                    if key not in objects:
                        return R2ObjectInfo(False, key, 404)
                    data = objects[key]
                    return R2ObjectInfo(True, key, 200, content_length=len(data), etag=hashlib.md5(data).hexdigest())

                def put(key, data, *, filename, if_none_match):
                    self.assertEqual(if_none_match, "*")
                    if race and key == base:
                        objects[key] = original
                        return R2UploadResult(False, key, 412, precondition_failed=True)
                    self.assertNotIn(key, objects)
                    objects[key] = data
                    return R2UploadResult(True, key, 200)

                storage.head_object.side_effect = head
                storage.put_object.side_effect = put
                for _ in range(2):
                    scraper = BlogScraper(storage_client=storage)
                    scraper.session.get = Mock(return_value=http_response(200, second))
                    self.assertEqual(scraper.handle_image(URLS[1], "mao"), public_url(alternate))
                self.assertEqual(objects, {base: original, target: second})
                self.assertEqual([call.args[0] for call in storage.put_object.call_args_list],
                                 [base, target] if race else [target])

    def test_head_denial_or_occupied_hash_key_does_not_upload(self):
        for status, reason in ((403, "R2 HeadObject failed"), (200, "R2 key collision")):
            with self.subTest(status=status):
                storage = r2_storage()
                storage.head_object.return_value = R2ObjectInfo(status == 200, "occupied", status)
                scraper = BlogScraper(storage_client=storage)
                scraper.session.get = Mock(return_value=http_response(200, png_bytes()))
                with self.assertRaisesRegex(RuntimeError, reason):
                    scraper.handle_image(URLS[0], "mao")
                storage.put_object.assert_not_called()

    def test_non_http_inline_image_is_left_untouched(self):
        scraper = BlogScraper(storage_client=FakeStorage())
        self.assertIsNone(scraper.handle_image("data:image/gif;base64,AAAA", "iko"))

    def test_source_title_is_used_verbatim_and_author_is_canonical(self):
        scraper = BlogScraper(storage_client=FakeStorage())
        soup = BeautifulSoup(
            '<div class="blog-list__title"><p class="date">2026.08.14</p><p class="title"> #10: [] </p>'
            '<p class="name">　椎名櫻月 </p></div><div class="blog-list__txt"><p class="txt">摘要</p></div>'
            '<div class="blog-list__more"><a href="/entry/1">詳細</a></div>'
            '<div class="blog-list__thumb"><img style="background:url(noimage.jpg)"></div>', 'html.parser')
        scraper.get_soup = Mock(return_value=soup)
        post, = scraper.parse_list_page(0)
        self.assertEqual((post.author_raw, post.author_en), ('椎名桜月', 'satsuki'))
        self.assertEqual(post.get_id(), hashlib.md5('satsuki-2026-08-14- #10: [] '.encode()).hexdigest())
        with tempfile.TemporaryDirectory() as directory:
            scraper.output_root = directory
            scraper.save_markdown(post, '<p>日記</p>')
            text = (Path(directory) / (post.get_id() + '.md')).read_text()
            self.assertEqual(read_frontmatter(split_frontmatter(text)[0])['title'], ' #10: [] ')
            with self.assertRaises(ValueError):
                scraper.save_markdown(post, '<p><img src="https://official.example/a.png"/></p>')
            self.assertEqual((Path(directory) / (post.get_id() + '.md')).read_text(), text)

    def test_failed_download_or_upload_does_not_leave_official_image_url(self):
        storage = FakeStorage()
        scraper = BlogScraper(storage_client=storage)
        scraper.get_soup = Mock(return_value=BeautifulSoup(
            '<div class="blog_detail__main"><img src="/one.png"/></div>', 'html.parser'))
        post = BlogPost('記事', '麻丘真央', 'mao', '2026-08-14', '', '/official', '')
        with tempfile.TemporaryDirectory() as directory:
            scraper.updates_dir = directory
            scraper.session.get = Mock(return_value=http_response(200, b'<html>failure</html>'))
            with self.assertRaisesRegex(RuntimeError, 'Image download failed'):
                scraper.process_content(post)
            self.assertEqual(storage.uploads, [])
            scraper.session.get.return_value = http_response(200, png_bytes())
            storage.upload_file = Mock(return_value=False)
            with self.assertRaisesRegex(RuntimeError, 'R2 upload failed'):
                scraper.process_content(post)

    def test_partial_failure_keeps_valid_posts_progress_and_tracked_cache(self):
        scraper = BlogScraper(storage_client=FakeStorage())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scraper.base_dir = directory
            scraper.output_root = str(root / 'blog_output')
            scraper.updates_dir = str(root / 'updates')
            scraper.latest_file = str(root / 'latest')
            historical = root / 'updates' / 'original.png'
            historical.parent.mkdir()
            historical.write_bytes(b'archived bytes')
            old = BlogPost('以前', '麻丘真央', 'mao', '2026-08-12', '', '/previous', '')
            good = BlogPost('記事', '麻丘真央', 'mao', '2026-08-14', '', '/good', '')
            bad = BlogPost('未完', '椎名桜月', 'satsuki', '2026-08-13', '', '/bad', '')
            (root / 'latest').write_text(old.get_id())
            scraper.parse_list_page = Mock(return_value=[good, bad, old])
            scraper.process_content = Mock(side_effect=['<p>日記</p>', RuntimeError('image error')])
            self.assertEqual(scraper.run(), 1)
            self.assertTrue((root / 'blog_output' / (good.get_id() + '.md')).is_file())
            self.assertFalse((root / 'blog_output' / (bad.get_id() + '.md')).exists())
            self.assertEqual((root / 'latest').read_text(), old.get_id())
            self.assertEqual((root / 'authors.txt').read_text(), '麻丘真央')
            self.assertEqual(historical.read_bytes(), b'archived bytes')


    def test_b2_upload_omits_if_none_match_when_conditional_writes_unsupported(self):
        storage = Mock(spec=R2Client)
        storage.supports_conditional_writes = False
        storage.root_folder_path = ""
        storage.build_object_key.side_effect = lambda author, filename: f"{author}/{filename}"
        storage.head_object.return_value = R2ObjectInfo(False, f"mao/{FILENAME}", 404)
        storage.put_object.return_value = R2UploadResult(True, f"mao/{FILENAME}", 200)
        scraper = BlogScraper(storage_client=storage)
        scraper.session.get = Mock(return_value=http_response(200, png_bytes()))

        url = scraper.handle_image(URLS[0], "mao")
        self.assertEqual(url, public_url(FILENAME))
        storage.put_object.assert_called_once()
        self.assertEqual(storage.put_object.call_args.args[0], f"mao/{FILENAME}")
        self.assertEqual(storage.put_object.call_args.kwargs, {"filename": FILENAME})


if __name__ == "__main__":
    unittest.main()
