import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from image_repair import OfficialBlogLocator, repair_images
from image_utils import validate_image_bytes
from post_contract import serialize_frontmatter
from r2_client import R2ObjectData, R2ObjectInfo, R2UploadResult
from scraper import BASE_URL, BLOG_LIST_URL, BlogPost
from test_image_health import KEY
from test_post_contract import PHOTO
from test_r2_client import http_response, png_bytes

SOURCE = BASE_URL + '/images/mobPhoto.png'


def list_html(title, day, link):
    return (f'<div class="blog-list__title"><p class="date">{day}</p><p class="title">{title}</p>'
            '<p class="name">麻丘真央</p></div><div class="blog-list__txt"><p class="txt">摘要</p></div>'
            f'<div class="blog-list__more"><a href="{link}">詳細</a></div>'
            '<div class="blog-list__thumb"><img style="background:url(noimage.jpg)"></div>')


class ImageRepairTests(unittest.TestCase):
    def setUp(self):
        self.data = png_bytes()
        self.post = BlogPost('写真', '麻丘真央', 'mao', '2026-08-04', '', '/entry/2', '')
        self.resource = {'url': PHOTO, 'object_key': KEY, 'status': 'r2_missing', 'references': [
            {'post_id': self.post.get_id(), 'author_en': 'mao', 'date': self.post.date, 'title': self.post.title}
        ]}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.markdown = Path(directory.name) / (self.post.get_id() + '.md')
        self.original = serialize_frontmatter('写真', self.post.date, '麻丘真央', cover=PHOTO) + f'<img src="{PHOTO}"/>'
        self.markdown.write_text(self.original)
        self.resource['references'][0]['filepath'] = str(self.markdown)
        self.addCleanup(lambda: self.assertEqual(self.markdown.read_text(), self.original))
        self.session = Mock()
        self.session.get.side_effect = self.official
        self.storage = Mock()
        self.storage.put_object.return_value = R2UploadResult(True, KEY, 200)
        self.locator = OfficialBlogLocator(self.session)

    def official(self, url, **kwargs):
        responses = {
            BLOG_LIST_URL + '?page=0': list_html('新しい', '2026.08.05', '/entry/1').encode(),
            BLOG_LIST_URL + '?page=1': list_html('写真', '2026.08.04', '/entry/2').encode(),
            BLOG_LIST_URL + '?page=2': list_html('古い', '2026.08.03', '/entry/3').encode(),
            BASE_URL + '/entry/2': b'<div class="blog_detail__main"><img src="/images/mobPhoto.png"/></div>',
            SOURCE: self.data,
        }
        return http_response(200, responses[url], **{'Content-Type': 'text/html; charset=utf-8'} if url != SOURCE else {})

    def test_preview_locates_exact_image_without_writing(self):
        preview, = repair_images([self.resource], self.locator, self.storage)
        self.assertEqual((preview['status'], preview['source_url']), ('ready', SOURCE))
        self.storage.put_object.assert_not_called()
        self.assertEqual(self.session.get.call_count, 5)

    def test_hash_suffix_requires_the_official_image_to_match(self):
        digest = validate_image_bytes(self.data).md5[:8]
        for prefix, expected in ((digest, "ready"), ("00000000", "unresolved_source")):
            with self.subTest(prefix=prefix):
                hashed = f"mobPhoto-{prefix}.png"
                resource = dict(self.resource, url=PHOTO.replace("mobPhoto.png", hashed),
                                object_key=KEY.replace("mobPhoto.png", hashed))
                result, = repair_images([resource], self.locator, self.storage)
                self.assertEqual(result["status"], expected)
                if expected == "ready":
                    self.assertEqual(result["source_url"], SOURCE)
        self.storage.put_object.assert_not_called()

    def test_missing_and_corrupt_images_use_same_key_and_distinct_conditions(self):
        expected = validate_image_bytes(self.data).sha256
        for head, data, condition in (
            (R2ObjectInfo(False, KEY, 404), None, {'if_none_match': '*'}),
            (R2ObjectInfo(True, KEY, 200), R2ObjectData(True, KEY, 200, etag='"bad"', data=b'bad'), {'if_match': '"bad"'}),
        ):
            self.storage.head_object.return_value = head
            self.storage.get_object.return_value = data
            verified = {'status': 'healthy', 'r2_check': {'state': 'r2_ok', 'validation': {'sha256': expected}},
                        'public_check': {'validation': {'sha256': expected}}}
            with patch('image_repair.check_image_resource', return_value=verified) as verify:
                result, = repair_images([self.resource], self.locator, self.storage, execute=True)
            self.assertEqual((result['status'], result['object_key']), ('repaired_verified', KEY))
            self.storage.put_object.assert_called_with(KEY, self.data, filename='mobPhoto.png', verify_head=True, **condition)
            self.assertTrue(verify.call_args.kwargs['force_r2_get'])

    def test_healthy_object_and_conflict_do_not_allow_overwrite(self):
        self.storage.head_object.return_value = R2ObjectInfo(True, KEY, 200)
        self.storage.get_object.return_value = R2ObjectData(True, KEY, 200, etag='"healthy"', data=self.data)
        result, = repair_images([self.resource], self.locator, self.storage, execute=True)
        self.assertEqual(result['status'], 'skipped_healthy')
        self.storage.put_object.assert_not_called()
        self.storage.head_object.return_value = R2ObjectInfo(False, KEY, 404)
        self.storage.put_object.return_value = R2UploadResult(False, KEY, 412, precondition_failed=True)
        result, = repair_images([self.resource], self.locator, self.storage, execute=True)
        self.assertEqual(result['status'], 'skipped_concurrent_change')
        self.storage.put_object.assert_called_once()

    def test_unresolved_and_corrupt_source_are_never_written(self):
        incorrect = dict(self.resource, references=[])
        result, = repair_images([incorrect], self.locator, self.storage, execute=True)
        self.assertEqual(result['status'], 'unresolved_source')
        self.data = b'<html>error</html>'
        result, = repair_images([self.resource], self.locator, self.storage, execute=True)
        self.assertEqual(result['status'], 'validation_failed')
        self.storage.put_object.assert_not_called()

    def test_repair_cap_applies_before_requests(self):
        other = dict(self.resource, url=PHOTO.replace('mobPhoto.png', 'second.png'), object_key=KEY.replace('mobPhoto.png', 'second.png'))
        with self.assertRaisesRegex(ValueError, 'exceed'):
            repair_images([self.resource, other], self.locator, self.storage, execute=True, max_repairs=1)
        self.storage.put_object.assert_not_called()
        self.session.get.assert_not_called()

    def test_b2_without_conditional_writes_omits_precondition_headers(self):
        expected = validate_image_bytes(self.data).sha256
        self.storage.supports_conditional_writes = False
        for head, data in (
            (R2ObjectInfo(False, KEY, 404), None),
            (R2ObjectInfo(True, KEY, 200), R2ObjectData(True, KEY, 200, etag='"bad"', data=b'bad')),
            (R2ObjectInfo(True, KEY, 200), R2ObjectData(True, KEY, 200, etag=None, data=b'bad')),
        ):
            with self.subTest(head_exists=head.exists, etag=getattr(data, 'etag', None)):
                self.storage.put_object.reset_mock()
                self.storage.head_object.return_value = head
                self.storage.get_object.return_value = data
                verified = {
                    'status': 'healthy',
                    'r2_check': {'state': 'r2_ok', 'validation': {'sha256': expected}},
                    'public_check': {'validation': {'sha256': expected}},
                }
                with patch('image_repair.check_image_resource', return_value=verified) as verify:
                    result, = repair_images([self.resource], self.locator, self.storage, execute=True)
                self.assertEqual((result['status'], result['object_key']), ('repaired_verified', KEY))
                self.storage.put_object.assert_called_once_with(
                    KEY, self.data, filename='mobPhoto.png', verify_head=True
                )
                kwargs = self.storage.put_object.call_args.kwargs
                self.assertNotIn('if_none_match', kwargs)
                self.assertNotIn('if_match', kwargs)
                self.assertTrue(verify.call_args.kwargs['force_r2_get'])

    def test_b2_skips_healthy_object_without_uploading(self):
        self.storage.supports_conditional_writes = False
        self.storage.head_object.return_value = R2ObjectInfo(True, KEY, 200)
        self.storage.get_object.return_value = R2ObjectData(True, KEY, 200, etag='"healthy"', data=self.data)
        result, = repair_images([self.resource], self.locator, self.storage, execute=True)
        self.assertEqual(result['status'], 'skipped_healthy')
        self.storage.put_object.assert_not_called()
