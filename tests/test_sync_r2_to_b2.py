import base64
import gzip
import hashlib
import hmac
import io
import json
import os
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, quote, unquote, urlsplit

import requests

import sync_r2_to_b2 as sync


NOW = datetime(2026, 12, 3, 12, 34, 56, tzinfo=timezone.utc)
DATA = b"test photo"
MD5 = hashlib.md5(DATA).hexdigest()
OTHER_MD5 = "0" * 32
R2 = sync.Bucket("R2", "https://account.r2.cloudflarestorage.com", "auto", "source",
                 "source-test-access", "source-test-secret")
B2 = sync.Bucket("B2", sync.B2_DEFAULT_ENDPOINT, "us-east-005", "destination",
                 "destination-test-access", "destination-test-secret")
ENV = {
    "R2_ACCOUNT_ID": "account",
    "R2_BUCKET_NAME": R2.name,
    "R2_ACCESS_KEY_ID": R2.access_key,
    "R2_SECRET_ACCESS_KEY": R2.secret_key,
    "B2_BUCKET_NAME": B2.name,
    "B2_ACCESS_KEY_ID": B2.access_key,
    "B2_SECRET_ACCESS_KEY": B2.secret_key,
}


def response(status=200, body=b"", **headers):
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers)
    result._content = body
    result._content_consumed = True
    result.raw = Mock()
    result.raw._original_response = None
    result.raw.read.return_value = body
    return result


def list_page(rows=(), *, truncated=False, token=None, encoded=False, namespaced=True):
    attrs = {"xmlns": "http://s3.amazonaws.com/doc/2006-03-01/"} if namespaced else {}
    root = ET.Element("ListBucketResult", attrs)
    ET.SubElement(root, "IsTruncated").text = str(truncated).lower()
    if token is not None:
        ET.SubElement(root, "NextContinuationToken").text = token
    if encoded:
        ET.SubElement(root, "EncodingType").text = "url"
    for key, size, etag in rows:
        item = ET.SubElement(root, "Contents")
        ET.SubElement(item, "Key").text = quote(key, safe="/") if encoded else key
        ET.SubElement(item, "Size").text = str(size)
        if etag is not None:
            ET.SubElement(item, "ETag").text = etag
    return response(body=ET.tostring(root))


def object_row(key, size=len(DATA), etag=MD5):
    return key, size, etag


class ClientTests(unittest.TestCase):
    def setUp(self):
        adapter = patch.object(requests.adapters.HTTPAdapter, "send", autospec=True)
        self.send = adapter.start()
        self.addCleanup(adapter.stop)

    def assert_signature(self, request, bucket, uri, query, *, accept_encoding=None):
        payload_hash = hashlib.sha256(b"").hexdigest()
        names = "host;x-amz-content-sha256;x-amz-date"
        encoding_header = ""
        if accept_encoding is not None:
            names = "accept-encoding;" + names
            encoding_header = f"accept-encoding:{accept_encoding}\n"
        canonical = (
            f"GET\n{uri}\n{query}\n{encoding_header}host:{urlsplit(bucket.endpoint).netloc}\n"
            f"x-amz-content-sha256:{payload_hash}\nx-amz-date:20261203T123456Z\n\n{names}\n{payload_hash}"
        )
        scope = f"20261203/{bucket.region}/s3/aws4_request"
        to_sign = f"AWS4-HMAC-SHA256\n20261203T123456Z\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
        key = f"AWS4{bucket.secret_key}".encode()
        for part in ("20261203", bucket.region, "s3", "aws4_request"):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        expected = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(request.headers["Authorization"],
                         f"AWS4-HMAC-SHA256 Credential={bucket.access_key}/{scope}, "
                         f"SignedHeaders={names}, Signature={expected}")

    def test_signer_matches_aws_published_example(self):
        # AWS S3 SigV4 header-based authentication, GET Object example.
        bucket = sync.Bucket("S3", "https://examplebucket.s3.amazonaws.com", "us-east-1",
                             "examplebucket", "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
        headers = sync.sign_request(bucket, "GET", "/test.txt", "", sync.EMPTY_SHA256,
                                    datetime(2013, 5, 24, tzinfo=timezone.utc), {"Range": "bytes=0-9"})
        self.assertTrue(headers["Authorization"].endswith(
            "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
        ))

    def test_region_scopes_and_exact_key_encoding_at_transport(self):
        key = "archive/blog/mao/日本語 +%?#&!//part/.././photo.jpg"
        suffix = "/archive/blog/mao/%E6%97%A5%E6%9C%AC%E8%AA%9E%20%2B%25%3F%23%26%21//part/.././photo.jpg"
        for bucket in (R2, B2):
            with self.subTest(region=bucket.region), sync.S3Client(bucket) as client:
                self.send.return_value = response(body=DATA)
                with patch.object(sync, "datetime") as clock:
                    clock.now.return_value = NOW
                    client.get_object(sync.ObjectInfo(key, len(DATA), MD5))
                request = self.send.call_args.args[1]
                uri = "/" + bucket.name + suffix
                self.assertEqual(request.url, bucket.endpoint + uri)
                self.assert_signature(request, bucket, uri, "", accept_encoding="identity")

    def test_listing_pages_encode_and_sign_query_with_opaque_token(self):
        prefix = "archive/blog/日本 +/"
        token = "next+=/%E2&?字"
        first = prefix + "one%20+.jpg"
        second = prefix + "two&#.jpg"
        self.send.side_effect = [
            list_page([object_row(first)], truncated=True, token=token, encoded=True),
            list_page([object_row(second)], namespaced=False),
        ]
        with sync.S3Client(R2, read_only=True) as client, patch.object(sync, "datetime") as clock:
            clock.now.return_value = NOW
            result = list(client.list_objects(prefix))
        self.assertEqual(result, [sync.ObjectInfo(key, len(DATA), MD5) for key in (first, second)])
        first_query = "encoding-type=url&list-type=2&prefix=archive%2Fblog%2F%E6%97%A5%E6%9C%AC%20%2B%2F"
        second_query = "continuation-token=next%2B%3D%2F%25E2%26%3F%E5%AD%97&" + first_query
        for call, query in zip(self.send.call_args_list, (first_query, second_query)):
            request = call.args[1]
            self.assertEqual(request.url, f"{R2.endpoint}/source?{query}")
            self.assert_signature(request, R2, "/source", query)
        self.assertEqual(sync.canonical_query({"z": " ", "あ": "+", "a": "/", "~": ""}),
                         "%E3%81%82=%2B&a=%2F&z=%20&~=")

    def test_invalid_pagination_fails_instead_of_using_a_partial_listing(self):
        for pages, error in (
            ([list_page(truncated=True)], "missing or repeated continuation token"),
            ([list_page(truncated=True, token="same")] * 2, "missing or repeated continuation token"),
            ([list_page([object_row("other/a.jpg")])], "invalid or duplicate object"),
            ([response(body=b"<ListBucketResult>")], "invalid listing"),
        ):
            with self.subTest(error=error), sync.S3Client(R2) as client:
                self.send.side_effect = pages
                with self.assertRaisesRegex(sync.MigrationError, error):
                    list(client.list_objects("archive/blog/"))

    def test_head_bucket_and_source_write_protection(self):
        self.send.return_value = response()
        with sync.S3Client(R2, read_only=True) as client:
            client.head_bucket()
            with self.assertRaisesRegex(sync.MigrationError, "read-only"):
                client.put_object("a.jpg", DATA, hashlib.md5(DATA), {}, None)
        self.send.assert_called_once()
        request = self.send.call_args.args[1]
        self.assertEqual((request.method, request.url), ("HEAD", R2.endpoint + "/source"))

    def test_exponential_backoff_for_transport_errors_and_all_transient_statuses(self):
        failures = [requests.ConnectionError("may contain sensitive details"),
                    sync.TransportError("interrupted read")]
        failures += [response(status=status) for status in (408, 429, 500, 502, 503, 504)]
        self.send.side_effect = failures + [response(body=DATA)]
        with sync.S3Client(R2, max_retries=8, retry_backoff=0.25) as client, patch.object(sync.time, "sleep") as sleep:
            _, downloaded, _ = client.get_object(sync.ObjectInfo("a.jpg", len(DATA), MD5))
        self.assertEqual(downloaded, DATA)
        self.assertEqual(self.send.call_count, 9)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25 * 2**i for i in range(8)])

    def test_retry_exhaustion_and_permanent_errors(self):
        for status, retries, expected in ((503, 2, 3), (403, 5, 1), (302, 5, 1), (503, 0, 1)):
            with self.subTest(status=status, retries=retries), sync.S3Client(
                R2, max_retries=retries, retry_backoff=0,
            ) as client:
                self.send.reset_mock()
                self.send.side_effect = [response(status) for _ in range(expected)]
                with self.assertRaisesRegex(sync.MigrationError, f"HTTP {status}"):
                    client.head_bucket()
                self.assertEqual(self.send.call_count, expected)

    def test_checks_content_length_list_size_and_both_source_etags(self):
        for size, etag, headers, error in (
            (len(DATA), MD5, {"Content-Length": "100"}, "Content-Length does not match"),
            (len(DATA), MD5, {"Content-Length": "bad"}, "Invalid download Content-Length"),
            (len(DATA) + 1, MD5, {}, "size does not match"),
            (len(DATA), OTHER_MD5, {}, "MD5 does not match"),
            (len(DATA), MD5, {"ETag": OTHER_MD5}, "MD5 does not match"),
            (len(DATA), MD5 + "-2", {"ETag": OTHER_MD5}, "MD5 does not match"),
        ):
            with self.subTest(headers=headers, size=size, etag=etag), sync.S3Client(R2) as client:
                self.send.return_value = response(body=DATA, **headers)
                with self.assertRaisesRegex(sync.MigrationError, error):
                    client.get_object(sync.ObjectInfo("a.jpg", size, etag))

    def test_get_object_overrides_default_accept_encoding_for_plain_text(self):
        body = b"plain-text caption\n"
        etag = hashlib.md5(body).hexdigest()
        self.send.return_value = response(body=body, **{"Content-Type": "text/plain",
                                                        "Content-Length": str(len(body)), "ETag": etag})
        with sync.S3Client(R2, read_only=True) as client:
            session = client._session()
            self.assertIn("gzip", session.headers["Accept-Encoding"])
            _, downloaded, digest = client.get_object(sync.ObjectInfo("caption.txt", len(body), etag))
        request = self.send.call_args.args[1]
        self.assertEqual(request.headers["Accept-Encoding"], "identity")
        self.assertEqual(downloaded, body)
        self.assertEqual(digest.hexdigest(), etag)

    def test_preserves_encoded_bytes_and_sends_integrity_headers_without_conditions(self):
        raw = gzip.compress(DATA)
        digest = hashlib.md5(raw)
        download = response(body=raw, **{"Content-Type": "image/custom", "Content-Encoding": "gzip",
                                        "Content-Length": str(len(raw)), "ETag": digest.hexdigest()})
        self.send.side_effect = [download, response(ETag=f'"{digest.hexdigest().upper()}"')]
        cache_control = "public, max-age=31536000, immutable"
        with sync.S3Client(R2) as source, sync.S3Client(B2) as dest:
            headers, body, md5 = source.get_object(sync.ObjectInfo("a.jpg", len(raw), digest.hexdigest()))
            self.assertEqual(dest.put_object("a.jpg", body, md5, headers, cache_control), digest.hexdigest())
        download.raw.read.assert_called_once_with(decode_content=False)
        get_request, upload = [call.args[1] for call in self.send.call_args_list]
        self.assertEqual(get_request.headers["Accept-Encoding"], "identity")
        self.assertEqual(upload.body, raw)
        self.assertEqual(upload.headers["Content-Length"], str(len(raw)))
        self.assertEqual(upload.headers["Content-MD5"], base64.b64encode(digest.digest()).decode())
        self.assertEqual(upload.headers["Content-Type"], "image/custom")
        self.assertEqual(upload.headers["Content-Encoding"], "gzip")
        self.assertEqual(upload.headers["Cache-Control"], cache_control)
        self.assertIn("cache-control;content-encoding;content-md5;content-type;host;", upload.headers["Authorization"])
        self.assertNotIn("If-Match", upload.headers)
        self.assertNotIn("If-None-Match", upload.headers)

    def test_mime_fallback_zero_byte_upload_and_upload_etag_mismatch(self):
        empty_md5 = hashlib.md5(b"")
        self.send.side_effect = [response(ETag=empty_md5.hexdigest()), response(ETag=OTHER_MD5)]
        with sync.S3Client(B2) as client:
            client.put_object("a.png", b"", empty_md5, {}, None)
            with self.assertRaisesRegex(sync.MigrationError, "Upload response ETag"):
                client.put_object("b.unknown-ext", DATA, hashlib.md5(DATA), {}, None)
        first, second = [call.args[1] for call in self.send.call_args_list]
        self.assertEqual(first.headers["Content-Type"], "image/png")
        self.assertEqual(first.headers["Content-Length"], "0")
        self.assertEqual(second.headers["Content-Type"], "application/octet-stream")
        self.assertNotIn("Cache-Control", first.headers)

    def test_each_thread_reuses_its_own_session_and_closes_it(self):
        barrier = threading.Barrier(2)

        def check_twice():
            client.head_bucket()
            barrier.wait(timeout=5)
            client.head_bucket()
            return client._session()

        self.send.side_effect = lambda *_args, **_kwargs: response()
        with patch.object(requests.Session, "close", autospec=True) as close:
            with sync.S3Client(R2) as client, ThreadPoolExecutor(max_workers=2) as pool:
                sessions = list(pool.map(lambda _: check_twice(), range(2)))
        self.assertIsNot(*sessions)
        adapters = [call.args[0] for call in self.send.call_args_list]
        self.assertEqual(adapters.count(adapters[0]), 2)
        self.assertEqual(adapters.count(adapters[1]), 2)
        self.assertCountEqual([call.args[0] for call in close.call_args_list], sessions)


class CliTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, ENV, clear=True)
        self.addCleanup(environment.stop)
        environment.start()
        dotenv = patch.object(sync, "load_dotenv")
        self.load_dotenv = dotenv.start()
        self.addCleanup(dotenv.stop)
        adapter = patch.object(requests.adapters.HTTPAdapter, "send", autospec=True)
        self.send = adapter.start()
        self.addCleanup(adapter.stop)
        self.out = io.StringIO()
        self.err = io.StringIO()

    def run_cli(self, argv, *, source_rows=(), destination_rows=(), download=None, upload=None):
        def dispatch(_adapter, request, **_options):
            url = urlsplit(request.url)
            params = parse_qs(url.query, keep_blank_values=True)
            is_source = url.netloc == urlsplit(R2.endpoint).netloc
            if "list-type" in params:
                self.assertEqual(request.method, "GET")
                prefix, = params["prefix"]
                rows = source_rows if is_source else destination_rows
                return list_page([row for row in rows if row[0].startswith(prefix)])
            if is_source:
                self.assertEqual(request.method, "GET")
                return download(request) if download else response(body=DATA)
            self.assertEqual(request.method, "PUT")
            return upload(request) if upload else response(ETag=MD5)

        self.send.reset_mock()
        self.send.side_effect = dispatch
        self.out = io.StringIO()
        self.err = io.StringIO()
        with redirect_stdout(self.out), redirect_stderr(self.err):
            return sync.main(argv)

    def requests(self, method=None, *, listing=None):
        result = [call.args[1] for call in self.send.call_args_list]
        return [
            request for request in result if (method is None or request.method == method)
            and (listing is None or ("list-type=" in request.url) == listing)
        ]

    def put_keys(self):
        return sorted(unquote(urlsplit(request.url).path).split("/", 2)[2] for request in self.requests("PUT"))

    def test_dotenv_is_loaded_before_prefix_defaults_and_config_has_precedence(self):
        def config():
            os.environ.update({
                "R2_BLOG_PREFIX": "custom/source", "B2_PREFIX": "custom/dest",
                "R2_REGION": "r2-env-region", "B2_REGION": "b2-env-region",
                "B2_ENDPOINT": "https://s3.eu-central-003.backblazeb2.com",
            })

        self.load_dotenv.side_effect = config
        self.assertEqual(self.run_cli(["--dry-run", "--b2-region", "b2-cli-region"]), 0)
        source, dest = self.requests(listing=True)
        self.assertEqual(parse_qs(urlsplit(source.url).query)["prefix"], ["custom/source/"])
        self.assertEqual(parse_qs(urlsplit(dest.url).query)["prefix"], ["custom/dest/"])
        self.assertIn("/r2-env-region/s3/aws4_request", source.headers["Authorization"])
        self.assertIn("/b2-cli-region/s3/aws4_request", dest.headers["Authorization"])
        self.assertTrue(dest.url.startswith("https://s3.eu-central-003.backblazeb2.com/"))
        self.load_dotenv.assert_called_once()

    def test_b2_region_inference_and_fallback(self):
        for endpoint, region in (
            ("https://s3.us-east-005.backblazeb2.com", "us-east-005"),
            ("https://s3.EU-CENTRAL-003.backblazeb2.com/", "eu-central-003"),
            ("https://storage.example.com", "us-east-005"),
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(sync.infer_b2_region(endpoint), region)
                self.assertEqual(self.run_cli(["--dry-run", "--b2-endpoint", endpoint]), 0)
                self.assertIn(f"/{region}/s3/aws4_request", self.requests()[-1].headers["Authorization"])

    def test_dry_run_counts_sizes_placeholders_and_key_samples_without_object_requests(self):
        source = [
            object_row("archive/blog/"),
            object_row("archive/blog/mao/"),
            object_row("archive/blog/mao/same.jpg", etag=f'"{MD5.upper()}"'),
            object_row("archive/blog/mao/テスト +.jpg", size=17),
        ]
        dest = [object_row("mao/"), object_row("mao/same.jpg")]
        code = self.run_cli(["--dry-run"], source_rows=source, destination_rows=dest)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.requests()), 2)
        for text in ("Source: 2 objects, 27 bytes", "Already synced: 1", "To transfer: 1 objects, 17 bytes",
                     "Ignored directory placeholders: 2 source, 1 destination",
                     '"archive/blog/mao/テスト +.jpg" -> "mao/テスト +.jpg"'):
            self.assertIn(text, self.out.getvalue())

    def test_incremental_comparisons_force_and_multipart_policy(self):
        source = [object_row("archive/blog/mao/" + name, etag=etag) for name, etag in (
            ("same.jpg", MD5), ("different.jpg", MD5), ("missing.jpg", MD5),
            ("size.jpg", MD5), ("multipart.jpg", MD5 + "-3"), ("unknown.jpg", None),
        )]
        dest = [
            object_row("images/mao/same.jpg", etag=f'"{MD5.upper()}"'),
            object_row("images/mao/different.jpg", etag=OTHER_MD5),
            object_row("images/mao/size.jpg", size=len(DATA) + 1),
            object_row("images/mao/multipart.jpg"),
            object_row("images/mao/unknown.jpg", etag=None),
        ]
        default = ["different.jpg", "missing.jpg", "size.jpg", "unknown.jpg"]
        for options, expected in (
            ([], default), (["--force"], default + ["same.jpg", "multipart.jpg"]),
            (["--reupload-multipart"], default + ["multipart.jpg"]),
        ):
            with self.subTest(options=options):
                code = self.run_cli(["--dest-prefix", "/images/"] + options,
                                    source_rows=source, destination_rows=dest)
                self.assertEqual(code, 0)
                self.assertEqual(self.put_keys(), sorted("images/mao/" + name for name in expected))
                self.assertEqual(len(self.requests("GET", listing=False)), len(expected))

    def test_verify_reports_missing_size_etag_and_extra_and_is_read_only(self):
        source = [object_row(f"archive/blog/mao/{name}.jpg") for name in ("missing", "size", "etag", "one")]
        dest = [object_row("mao/size.jpg", size=len(DATA) + 1), object_row("mao/etag.jpg", etag=OTHER_MD5),
                object_row("mao/one.jpg", etag=MD5 + "-2"), object_row("mao/extra.jpg")]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "report.json"
            code = self.run_cli(["--verify", "--limit", "0", "--report", str(path)],
                                source_rows=source, destination_rows=dest)
            report = json.loads(path.read_text())
        self.assertEqual(code, 1)
        self.assertEqual(len(self.requests()), 2)
        self.assertIn("Missing: 1, mismatched: 2, destination-only: 1", self.out.getvalue())
        self.assertEqual(report["summary"]["source_count"], 4)
        self.assertEqual({obj.get("difference", obj["status"]) for obj in report["objects"]},
                         {"missing", "size_mismatch", "etag_mismatch", "unexpected_destination"})

    def test_verify_pass_ignores_placeholders_and_other_members(self):
        source = [object_row("archive/blog/mao/one.jpg"), object_row("archive/blog/mao/sub/"),
                  object_row("archive/blog/not-mao/two.jpg")]
        dest = [object_row("images/mao/one.jpg", etag=f'"{MD5.upper()}"'),
                object_row("images/not-mao/three.jpg")]
        code = self.run_cli(["--verify", "--dest-prefix", "images", "--subprefix", "mao/"],
                            source_rows=source, destination_rows=dest)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.requests()), 2)
        self.assertIn("Already synced: 1", self.out.getvalue())

    def test_subprefix_limit_and_report_with_no_credentials(self):
        source = [object_row("archive/blog/mao/0-synced.jpg"), object_row("archive/blog/mao/a.jpg"),
                  object_row("archive/blog/mao/b.jpg"), object_row("archive/blog/maoko/other.jpg")]
        dest = [object_row("photos/mao/0-synced.jpg"), object_row("photos/maoko/other.jpg")]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "report.json"
            code = self.run_cli(["--subprefix", "mao", "--dest-prefix", "photos", "--limit", "1",
                                 "--workers", "1", "--report", str(path)],
                                source_rows=source, destination_rows=dest)
            data = path.read_text(encoding="utf-8")
            report = json.loads(data)
        self.assertEqual(code, 0)
        self.assertEqual(self.put_keys(), ["photos/mao/a.jpg"])
        self.assertEqual(report["config"]["destination"]["region"], "us-east-005")
        self.assertEqual(report["config"]["subprefix"], "mao/")
        self.assertEqual(report["summary"]["deferred"], 1)
        self.assertEqual(report["summary"]["transferred"], 1)
        self.assertEqual(report["summary"]["bytes_transferred"], len(DATA))
        self.assertEqual(report["summary"]["destination_count"], 1)
        self.assertEqual({item["status"] for item in report["objects"]}, {"transferred", "missing"})
        for credential in (R2.access_key, R2.secret_key, B2.access_key, B2.secret_key):
            self.assertNotIn(credential, data)

    def test_failed_transfer_retains_other_results_and_returns_nonzero(self):
        def download(request):
            length = "100" if request.url.endswith("length.jpg") else str(len(DATA))
            return response(body=DATA, **{"Content-Length": length})

        def upload(request):
            return response(ETag=OTHER_MD5 if request.url.endswith("etag.jpg") else MD5)

        source = [object_row(f"archive/blog/mao/{name}.jpg") for name in ("length", "etag", "ok")]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "report.json"
            code = self.run_cli(["--report", str(path)], source_rows=source, download=download, upload=upload)
            report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(code, 1)
        self.assertEqual(self.put_keys(), ["mao/etag.jpg", "mao/ok.jpg"])
        self.assertEqual(report["summary"]["failed"], 2)
        self.assertEqual(report["summary"]["transferred"], 1)
        self.assertIn("Content-Length", self.err.getvalue())
        self.assertIn("Upload response ETag", self.err.getvalue())
        self.assertEqual(sorted(item["status"] for item in report["objects"]), ["failed", "failed", "transferred"])

    def test_listing_failure_never_starts_transfers_and_report_redacts_exception(self):
        self.send.side_effect = [list_page([object_row("archive/blog/mao/a.jpg")]),
                                 requests.ConnectionError(f"unexpected {B2.secret_key}")]
        with tempfile.TemporaryDirectory() as temp, redirect_stderr(self.err):
            path = Path(temp) / "report.json"
            self.assertEqual(sync.main(["--max-retries", "0", "--report", str(path)]), 1)
            data = path.read_text(encoding="utf-8")
        self.assertEqual(len(self.requests()), 2)
        self.assertIn("B2 ListObjectsV2: ConnectionError", data)
        self.assertNotIn(B2.secret_key, data)

    def test_refuses_write_modes_if_destination_points_to_r2(self):
        with redirect_stderr(self.err), self.assertRaises(SystemExit) as exc:
            sync.main(["--b2-endpoint", R2.endpoint])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("destination would write to R2", self.err.getvalue())
        self.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
