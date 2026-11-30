import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from image_health import check_image_resource, collect_references, scan_resources
from image_utils import validate_image_bytes
from post_contract import serialize_frontmatter
from r2_client import R2ObjectData, R2ObjectInfo
from test_post_contract import FILENAME, PHOTO, PHOTO_2
from test_r2_client import http_response, png_bytes

KEY = 'archive/blog/mao/mobPhoto.png'


class ImageHealthTests(unittest.TestCase):
    def test_collects_and_deduplicates_html_markdown_cover_and_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / FILENAME, Path(directory) / ('1' * 32 + '.md')]
            body = (f'<img src="{PHOTO}" srcset="{PHOTO_2} 2x"/>\n\n![写真](<{PHOTO}>)\n'
                    f'\n![参照][photo]\n\n[photo]: <{PHOTO_2}>\n')
            paths[0].write_text(serialize_frontmatter('題', '2026-08-06', '麻丘真央', cover=PHOTO) + body)
            paths[1].write_text(serialize_frontmatter('題', '2026-08-07', '椎名桜月') + f'<img src="{PHOTO}#same"/>')
            before = [path.read_bytes() for path in paths]
            refs, total, errors = collect_references(paths)
            self.assertEqual((total, errors), (2, []))
            self.assertEqual(refs[PHOTO][0].locations, ['body_html', 'cover', 'markdown'])
            self.assertEqual(refs[PHOTO_2][0].locations, ['body_html', 'markdown'])
            selected, total, errors = collect_references(paths, member='mao', date_to='2026-08-06', post_ids=[paths[0].stem])
            self.assertEqual((set(selected), total, errors), ({PHOTO, PHOTO_2}, 1, []))
            with patch('image_health.check_image_resource', side_effect=lambda url, *a, **kw: {'url': url}) as check:
                report = scan_resources(refs, workers=2, no_r2=True)
            self.assertEqual(check.call_count, 2)
            grouped = next(result for result in report if result['url'] == PHOTO)
            self.assertEqual(len(grouped['references']), 2)
            self.assertEqual([path.read_bytes() for path in paths], before)

    def test_status_filters_author_roster_without_changing_file_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            active = Path(directory) / FILENAME
            graduated = Path(directory) / ('2' * 32 + '.md')
            active.write_text(serialize_frontmatter('題', '2026-08-06', '麻丘真央', cover=PHOTO) + '<p>日記</p>')
            graduated.write_text(serialize_frontmatter('題', '2026-08-07', '西條和', cover=PHOTO_2) + '<p>日記</p>')
            for status, expected in (('active', PHOTO), ('graduated', PHOTO_2)):
                refs, count, errors = collect_references([graduated, active], status=status, limit=1)
                self.assertEqual((list(refs), count, errors), ([expected], 1, []))

    def check(self, responses, head, stored=None, force=False, url=PHOTO):
        session = Mock()
        session.get.side_effect = responses
        store = Mock()
        store.head_object.return_value = head
        store.get_object.return_value = stored
        result = check_image_resource(url, store, session=session, retry_backoff=0, force_r2_get=force)
        store.put_object.assert_not_called()
        return result, store, session

    def test_healthy_uses_etag_and_retries_public_errors(self):
        png = png_bytes()
        digest = validate_image_bytes(png).md5
        head = R2ObjectInfo(True, KEY, 200, len(png), etag=f'"{digest}"')
        checked, store, _ = self.check([requests.Timeout(), http_response(503), http_response(200, png)], head)
        self.assertEqual(checked['status'], 'healthy')
        self.assertEqual(checked['public_check']['attempts'], 3)
        store.get_object.assert_not_called()

    def test_distinguishes_missing_corrupt_cdn_and_transient(self):
        healthy = png_bytes()
        head = R2ObjectInfo(True, KEY, 200)
        obj = R2ObjectData(True, KEY, 200, data=healthy)
        cases = [
            ([http_response(404)], R2ObjectInfo(False, KEY, 404), None, 'r2_missing'),
            ([http_response(200, healthy)], head, R2ObjectData(True, KEY, 200, data=b'bad'), 'corrupted_image'),
            ([http_response(200, b'<html>bad</html>')], head, obj, 'cdn_error'),
            ([http_response(503)] * 3, head, obj, 'transient_error'),
            ([http_response(200, healthy)], R2ObjectInfo(False, KEY, 403), None, 'r2_auth_error'),
        ]
        for replies, head_result, get_result, status in cases:
            with self.subTest(status=status):
                checked, _, _ = self.check(replies, head_result, get_result, force=True)
                self.assertEqual(checked['status'], status)

    def test_external_image_is_checked_without_r2(self):
        checked, store, _ = self.check([http_response(200, png_bytes())], None, url='https://elsewhere.example/photo.png')
        self.assertEqual(checked['status'], 'non_r2_url')
        self.assertEqual(checked['public_check']['state'], 'public_ok')
        store.head_object.assert_not_called()
