import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from bs4 import BeautifulSoup

from post_contract import read_frontmatter, split_frontmatter
from scraper import BlogPost, BlogScraper
from test_r2_client import http_response, png_bytes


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
                "https://res.227wiki.eu.org/archive/blog/iko/S__34037763.jpg",
            )
            self.assertEqual(storage.uploads[0][1], "iko")
            self.assertEqual(storage.uploads[0][0].name, "S__34037763.jpg")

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


if __name__ == "__main__":
    unittest.main()
