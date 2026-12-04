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

    def configured_b2_client(self, extra_env=None):
        environment = {
            "B2_BUCKET_NAME": "227wiki-blog",
            "B2_ACCESS_KEY_ID": "b2access",
            "B2_SECRET_ACCESS_KEY": "b2secret",
        }
        if extra_env:
            environment.update(extra_env)
        with patch.dict(os.environ, environment, clear=True):
            client = R2Client(retry_backoff=0)
        self.assertTrue(client.connect())
        return client

    def test_b2_defaults_endpoint_infers_region_and_uses_empty_prefix(self):
        client = self.configured_b2_client()
        self.assertEqual(client.backend, "b2")
        self.assertEqual(client.endpoint, "https://s3.us-east-005.backblazeb2.com")
        self.assertEqual(client.region, "us-east-005")
        self.assertEqual(client.root_folder_path, "")
        self.assertFalse(client.supports_conditional_writes)
        self.assertEqual(client.build_object_key("mao", "img.jpg"), "mao/img.jpg")
        self.assertEqual(client.canonical_uri_for_key("mao/img.jpg"), "/227wiki-blog/mao/img.jpg")

    def test_b2_region_inference_and_explicit_overrides(self):
        eu_client = self.configured_b2_client({"B2_ENDPOINT": "https://s3.eu-central-003.backblazeb2.com"})
        self.assertEqual(eu_client.region, "eu-central-003")
        self.assertFalse(eu_client.supports_conditional_writes)

        overridden = self.configured_b2_client({
            "B2_ENDPOINT": "https://s3.us-east-005.backblazeb2.com",
            "B2_REGION": "us-west-004",
        })
        self.assertEqual(overridden.region, "us-west-004")

        with patch.dict(
            os.environ,
            {
                "R2_ACCOUNT_ID": "account",
                "R2_ACCESS_KEY_ID": "access",
                "R2_SECRET_ACCESS_KEY": "secret",
                "R2_BUCKET_NAME": "bucket",
                "R2_REGION": "wnam",
            },
            clear=True,
        ):
            r2_client = R2Client(retry_backoff=0)
        self.assertTrue(r2_client.connect())
        self.assertEqual(r2_client.region, "wnam")
        self.assertTrue(r2_client.supports_conditional_writes)

    def test_b2_sigv4_signs_with_b2_region(self):
        client = self.configured_b2_client()
        now = datetime(2026, 8, 12, tzinfo=timezone.utc)
        payload_hash = hashlib.sha256(b"test").hexdigest()
        uri = "/227wiki-blog/mao/img.jpg"
        headers = client._authorization_headers("PUT", uri, payload_hash, now)
        self.assertIn("Credential=b2access/20260812/us-east-005/s3/aws4_request", headers["Authorization"])

        # Independently verify the SigV4 signature matches region=us-east-005.
        canonical_headers = (
            f"host:s3.us-east-005.backblazeb2.com\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:20260812T000000Z\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = "\n".join(["PUT", uri, "", canonical_headers, signed_headers, payload_hash])
        scope = "20260812/us-east-005/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256",
            "20260812T000000Z",
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ])
        key = b"AWS4b2secret"
        for part in ("20260812", "us-east-005", "s3", "aws4_request"):
            key = R2Client._sign(key, part)
        expected_signature = R2Client._sign(key, string_to_sign).hex()
        self.assertIn(f"Signature={expected_signature}", headers["Authorization"])

        # Confirm signing key actually changes with region.
        client.region = "auto"
        auto_headers = client._authorization_headers("PUT", uri, payload_hash, now)
        self.assertNotEqual(headers["Authorization"], auto_headers["Authorization"])

    def test_b2_vs_r2_precedence_and_fallback(self):
        # B2 takes precedence when both B2_* and R2_* are populated.
        both = {
            "B2_BUCKET_NAME": "227wiki-blog",
            "B2_ACCESS_KEY_ID": "b2key",
            "B2_SECRET_ACCESS_KEY": "b2secret",
            "R2_ACCOUNT_ID": "r2acct",
            "R2_ACCESS_KEY_ID": "r2key",
            "R2_SECRET_ACCESS_KEY": "r2secret",
            "R2_BUCKET_NAME": "archive",
            "R2_BLOG_PREFIX": "archive/blog",
        }
        with patch.dict(os.environ, both, clear=True):
            client = R2Client(retry_backoff=0)
        self.assertTrue(client.connect())
        self.assertEqual((client.backend, client.bucket_name, client.root_folder_path), ("b2", "227wiki-blog", ""))

        # Explicit STORAGE_BACKEND=r2 selects R2 even when B2_* vars are present.
        with patch.dict(os.environ, dict(both, STORAGE_BACKEND="r2"), clear=True):
            forced_r2 = R2Client(retry_backoff=0)
        self.assertTrue(forced_r2.connect())
        self.assertEqual((forced_r2.backend, forced_r2.bucket_name, forced_r2.root_folder_path),
                         ("r2", "archive", "archive/blog"))

        # Empty B2_* env vars (as passed by GitHub Actions before secrets are added) fall back cleanly to R2.
        gha_pre_cutover = {
            "B2_ENDPOINT": "",
            "B2_REGION": "",
            "B2_BUCKET_NAME": "",
            "B2_ACCESS_KEY_ID": "",
            "B2_SECRET_ACCESS_KEY": "",
            "B2_PREFIX": "",
            "R2_ACCOUNT_ID": "r2acct",
            "R2_ACCESS_KEY_ID": "r2key",
            "R2_SECRET_ACCESS_KEY": "r2secret",
            "R2_BUCKET_NAME": "archive",
            "R2_BLOG_PREFIX": "archive/blog",
        }
        with patch.dict(os.environ, gha_pre_cutover, clear=True):
            fallback = R2Client(retry_backoff=0)
        self.assertTrue(fallback.connect())
        self.assertEqual(fallback.backend, "r2")
        self.assertEqual(fallback.endpoint, "https://r2acct.r2.cloudflarestorage.com")
        self.assertEqual(fallback.region, "auto")
        self.assertEqual(fallback.root_folder_path, "archive/blog")
        self.assertTrue(fallback.supports_conditional_writes)

        # STORAGE_BACKEND=b2 without credentials does NOT fabricate a default endpoint and fails connect().
        with patch.dict(os.environ, {"STORAGE_BACKEND": "b2"}, clear=True):
            missing_b2 = R2Client(retry_backoff=0)
        self.assertIsNone(missing_b2.endpoint)
        with patch("r2_client.tqdm.write"):
            self.assertFalse(missing_b2.connect())

    def test_b2_prefix_and_upload_key_building(self):
        client = self.configured_b2_client({"B2_PREFIX": "custom/blog"})
        self.assertEqual(client.build_object_key("mao", "img.jpg"), "custom/blog/mao/img.jpg")

        empty_prefix_client = self.configured_b2_client({"B2_PREFIX": ""})
        empty_prefix_client.session.put = Mock(return_value=http_response(200))
        with tempfile.NamedTemporaryFile(suffix=".jpg") as local_file:
            local_file.write(png_bytes())
            local_file.flush()
            self.assertTrue(empty_prefix_client.upload_file(local_file.name, "mao"))
        requested_url = empty_prefix_client.session.put.call_args.args[0]
        self.assertTrue(requested_url.startswith("https://s3.us-east-005.backblazeb2.com/227wiki-blog/mao/"))
        self.assertNotIn("/archive/blog/", requested_url)

    def test_put_object_cache_control_for_b2_and_r2(self):
        data = png_bytes()
        digest = hashlib.md5(data).hexdigest()

        # B2 sets immutable Cache-Control by default and signs it.
        b2_client = self.configured_b2_client()
        b2_client.session.put = Mock(return_value=http_response(200, ETag=f'"{digest}"'))
        self.assertTrue(b2_client.put_object("mao/photo.png", data).ok)
        headers = b2_client.session.put.call_args.kwargs["headers"]
        self.assertEqual(headers["Cache-Control"], "public, max-age=31536000, immutable")
        self.assertIn("cache-control", headers["Authorization"])

        # Explicit cache_control arg overrides default; empty string omits header.
        self.assertTrue(b2_client.put_object("mao/photo.png", data, cache_control="public, max-age=60").ok)
        self.assertEqual(b2_client.session.put.call_args.kwargs["headers"]["Cache-Control"], "public, max-age=60")
        self.assertTrue(b2_client.put_object("mao/photo.png", data, cache_control="").ok)
        self.assertNotIn("Cache-Control", b2_client.session.put.call_args.kwargs["headers"])

        # Env override works for B2.
        custom_b2 = self.configured_b2_client({"BLOG_UPLOAD_CACHE_CONTROL": "public, max-age=3600"})
        custom_b2.session.put = Mock(return_value=http_response(200, ETag=f'"{digest}"'))
        self.assertTrue(custom_b2.put_object("mao/photo.png", data).ok)
        self.assertEqual(custom_b2.session.put.call_args.kwargs["headers"]["Cache-Control"], "public, max-age=3600")

        # R2 omits Cache-Control by default, but honors explicit arg or env var.
        r2_client = self.configured_client()
        r2_client.session.put = Mock(return_value=http_response(200, ETag=f'"{digest}"'))
        self.assertTrue(r2_client.put_object("archive/blog/mao/photo.png", data).ok)
        self.assertNotIn("Cache-Control", r2_client.session.put.call_args.kwargs["headers"])
        self.assertTrue(r2_client.put_object("archive/blog/mao/photo.png", data, cache_control="public, max-age=120").ok)
        self.assertEqual(r2_client.session.put.call_args.kwargs["headers"]["Cache-Control"], "public, max-age=120")


if __name__ == "__main__":
    unittest.main()
