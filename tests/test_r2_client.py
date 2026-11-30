import base64
import hashlib
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from io import BytesIO

from PIL import Image
from requests import Response

from r2_client import R2Client


def png_bytes():
    buffer = BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="PNG")
    return buffer.getvalue()


def http_response(status, data=b"", **headers):
    response = Response()
    response.status_code = status
    response.headers.update(headers)
    response._content = data
    response._content_consumed = True
    return response


class R2ClientTests(unittest.TestCase):
    def configured_client(self):
        environment = {
            "R2_ACCOUNT_ID": "account",
            "R2_ACCESS_KEY_ID": "access",
            "R2_SECRET_ACCESS_KEY": "secret",
            "R2_BUCKET_NAME": "bucket",
        }
        with patch.dict(os.environ, environment, clear=True):
            client = R2Client(retry_backoff=0)
        self.assertTrue(client.connect())
        return client

    def test_signature_contains_r2_scope(self):
        client = self.configured_client()
        payload_hash = hashlib.sha256(b"test").hexdigest()
        headers = client._authorization_headers(
            "PUT",
            "/bucket/archive/blog/iko/file.jpg",
            payload_hash,
            datetime(2026, 8, 12, tzinfo=timezone.utc),
        )
        self.assertIn("/20260812/auto/s3/aws4_request", headers["Authorization"])
        self.assertEqual(headers["x-amz-date"], "20260812T000000Z")

    def test_bucket_check_uses_read_only_head_request(self):
        client = self.configured_client()
        response = Mock(status_code=200)
        client.session.head = Mock(return_value=response)

        self.assertTrue(client.check_bucket_access())

        requested_url = client.session.head.call_args.args[0]
        request_options = client.session.head.call_args.kwargs
        self.assertEqual(requested_url, "https://account.r2.cloudflarestorage.com/bucket")
        self.assertIn("Authorization", request_options["headers"])
        self.assertEqual(request_options["timeout"], 30)

    def test_bucket_check_reports_rejected_credentials(self):
        client = self.configured_client()
        client.session.head = Mock(return_value=Mock(status_code=403))

        with patch("r2_client.tqdm.write") as log:
            self.assertFalse(client.check_bucket_access())
        log.assert_called_once()

    def test_upload_uses_archive_blog_object_key(self):
        client = self.configured_client()
        response = http_response(200)
        client.session.put = Mock(return_value=response)
        with tempfile.NamedTemporaryFile(suffix=".jpg") as local_file:
            local_file.write(png_bytes())
            local_file.flush()
            self.assertTrue(client.upload_file(local_file.name, "iko"))

        requested_url = client.session.put.call_args.args[0]
        self.assertIn("/bucket/archive/blog/iko/", requested_url)
        self.assertNotIn("/Backup/Blog/", requested_url)

    def test_put_rejects_empty_bad_and_incomplete_images(self):
        client = self.configured_client()
        client.session.put = Mock()
        data = BytesIO()
        Image.new("RGB", (20, 20)).save(data, format="JPEG")
        for payload in (b"", b"<html>Missing</html>", data.getvalue()[:-40]):
            result = client.put_object("archive/blog/iko/photo.jpg", payload)
            self.assertFalse(result.ok)
        client.session.put.assert_not_called()

    def test_put_signs_checksum_and_creation_condition(self):
        client = self.configured_client()
        data = png_bytes()
        digest = hashlib.md5(data)
        client.session.put = Mock(return_value=http_response(200, ETag=f'"{digest.hexdigest()}"'))
        self.assertTrue(client.put_object("archive/blog/iko/photo.png", data, if_none_match="*").ok)
        headers = client.session.put.call_args.kwargs["headers"]
        self.assertEqual(headers["Content-MD5"], base64.b64encode(digest.digest()).decode())
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["If-None-Match"], "*")
        self.assertIn("if-none-match", headers["Authorization"])
        client.session.put.return_value = http_response(200, ETag='"' + '0' * 32 + '"')
        self.assertFalse(client.put_object("archive/blog/iko/photo.png", data).ok)

    def test_conditional_conflict_returns_without_retry(self):
        client = self.configured_client()
        client.session.put = Mock(return_value=http_response(412))
        result = client.put_object("archive/blog/iko/photo.png", png_bytes(), if_match="before")
        self.assertTrue(result.precondition_failed)
        self.assertEqual(client.session.put.call_count, 1)
        self.assertEqual(client.session.put.call_args.kwargs["headers"]["If-Match"], '"before"')

    def test_head_distinguishes_missing_auth_and_transient(self):
        client = self.configured_client()
        client.session.head = Mock(side_effect=[http_response(404), http_response(403), *[http_response(503)] * 3])
        key = "archive/blog/iko/photo.png"
        self.assertEqual(client.head_object(key).status_code, 404)
        self.assertEqual(client.head_object(key).error, "auth/forbidden")
        self.assertTrue(client.head_object(key).is_transient_error)

    def test_get_retries_and_detects_truncated_body(self):
        client = self.configured_client()
        data = png_bytes()
        client.session.get = Mock(side_effect=[http_response(503), http_response(200, data), http_response(404)])
        key = "archive/blog/iko/photo.png"
        result = client.get_object(key)
        self.assertEqual((result.data, result.attempts), (data, 2))
        self.assertEqual(client.get_object(key).status_code, 404)
        client.session.get = Mock(return_value=http_response(200, data, **{"Content-Length": str(len(data) + 5)}))
        self.assertTrue(client.get_object(key).is_transient_error)


if __name__ == "__main__":
    unittest.main()
