from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from server import BoundedThreadingHTTPServer, NetSpeedHandler, _app_version, _client_ip_from_peer


class ServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            NetSpeedHandler,
            max_workers=8,
            public_name="Lab network",
            max_download_bytes=2 * 1024 * 1024,
            max_upload_bytes=512 * 1024,
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.host, cls.port = cls.server.server_address

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def request(self, method: str, path: str, body=None, headers=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=3)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        content = response.read()
        result = response.status, response.getheaders(), content
        connection.close()
        return result

    @staticmethod
    def headers_dict(headers):
        return {name.lower(): value for name, value in headers}

    def test_config_returns_public_name_and_transfer_caps(self) -> None:
        status, headers, body = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {
            "name": "Lab network",
            "maxDownloadBytes": 2 * 1024 * 1024,
            "maxUploadBytes": 512 * 1024,
            "parallelStreams": 4,
            "clientIp": "127.0.0.1",
            "version": _app_version(),
        })
        found = self.headers_dict(headers)
        self.assertEqual(found["cache-control"], "no-store, no-cache, must-revalidate, max-age=0")
        self.assertEqual(found["x-netspeed-client-ip"], "127.0.0.1")
        self.assertEqual(found["x-netspeed-version"], _app_version())

    def test_config_uses_loopback_proxy_client_ip(self) -> None:
        status, _headers, body = self.request(
            "GET", "/api/config", headers={"X-Real-IP": "198.51.100.37"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["clientIp"], "198.51.100.37")

    def test_forwarded_ip_is_ignored_for_non_loopback_peer(self) -> None:
        self.assertEqual(
            _client_ip_from_peer("203.0.113.14", "198.51.100.37"),
            "203.0.113.14",
        )
        self.assertEqual(
            _client_ip_from_peer("127.0.0.1", "not-an-ip"),
            "127.0.0.1",
        )
        self.assertEqual(
            _client_ip_from_peer("::ffff:127.0.0.1", "2001:db8::1"),
            "2001:db8::1",
        )

    def test_app_version_uses_short_installed_revision(self) -> None:
        with TemporaryDirectory() as directory:
            revision_file = Path(directory) / "REVISION"
            revision_file.write_text("a" * 40 + "\n", encoding="ascii")
            with patch("server.REVISION_FILE", revision_file):
                self.assertEqual(_app_version(), "aaaaaaa")
            revision_file.write_text("unknown\n", encoding="ascii")
            with patch("server.REVISION_FILE", revision_file):
                self.assertEqual(_app_version(), "unknown")

    def test_static_page_has_security_headers(self) -> None:
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"NetSpeed", body)
        self.assertIn(b'id="client-ip"', body)
        self.assertIn(b'id="app-version"', body)
        self.assertIn(b'id="download-footnote"', body)
        self.assertIn(b'id="upload-footnote"', body)
        found = self.headers_dict(headers)
        self.assertIn("no-store", found["cache-control"])
        self.assertEqual(found["x-content-type-options"], "nosniff")
        self.assertNotIn("x-frame-options", found)
        self.assertIn("frame-ancestors 'self'", found["content-security-policy"])
        self.assertIn("https://*.e2b.app", found["content-security-policy"])
        self.assertIn("script-src 'self'", found["content-security-policy"])
        self.assertEqual(found["referrer-policy"], "no-referrer")

    def test_static_assets_are_served_from_fixed_allowlist(self) -> None:
        for path, content_type in (
            ("/styles.css", "text/css; charset=utf-8"),
            ("/app.js", "text/javascript; charset=utf-8"),
        ):
            with self.subTest(path=path):
                status, headers, body = self.request("GET", path)
                self.assertEqual(status, 200)
                found = self.headers_dict(headers)
                self.assertEqual(found["content-type"], content_type)
                self.assertIn("no-store", found["cache-control"])
                self.assertGreater(len(body), 100)

    def test_api_ping_is_empty_and_uncacheable(self) -> None:
        status, headers, body = self.request("GET", "/api/ping")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        found = self.headers_dict(headers)
        self.assertEqual(found["content-length"], "0")
        self.assertIn("no-store", found["cache-control"])

    def test_download_stream_has_exact_requested_length_and_no_compression(self) -> None:
        size = 128_371
        status, headers, body = self.request(
            "GET", f"/api/download?bytes={size}&nonce=test-run-1"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(body), size)
        found = self.headers_dict(headers)
        self.assertEqual(found["content-length"], str(size))
        self.assertEqual(found["content-encoding"], "identity")
        self.assertEqual(found["x-accel-buffering"], "no")
        self.assertEqual(found["accept-ranges"], "none")
        self.assertIn("no-store", found["cache-control"])

    def test_download_rejects_bad_or_duplicate_parameters(self) -> None:
        cases = (
            ("/api/download", 400),
            ("/api/download?bytes=", 400),
            ("/api/download?bytes=0", 400),
            ("/api/download?bytes=abc", 400),
            ("/api/download?bytes=1&bytes=2", 400),
            ("/api/download?bytes=1&nonce=bad%20nonce", 400),
            ("/api/download?bytes=1&nonce=a&nonce=b", 400),
            ("/api/download?bytes=2097153", 413),
            ("/api/download?bytes=" + ("9" * 5000), 413),
            ("/api/download?bytes=1&other=2", 400),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                status, _headers, _body = self.request("GET", path)
                self.assertEqual(status, expected)

    def test_upload_consumes_content_without_echoing_it(self) -> None:
        payload = bytes([0xA5]) * 32_768
        status, headers, body = self.request(
            "POST",
            "/api/upload",
            body=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        found = self.headers_dict(headers)
        self.assertEqual(found["content-length"], "0")
        self.assertIn("no-store", found["cache-control"])

    def test_upload_requires_type_and_rejects_oversized_length(self) -> None:
        status, _headers, _body = self.request("POST", "/api/upload", body=b"hello")
        self.assertEqual(status, 415)

        connection = http.client.HTTPConnection(self.host, self.port, timeout=3)
        connection.putrequest("POST", "/api/upload")
        connection.putheader("Content-Type", "application/octet-stream")
        connection.putheader("Content-Length", str(512 * 1024 + 1))
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 413)
        self.assertEqual(response.getheader("Connection"), "close")
        response.read()
        connection.close()

    def test_upload_rejects_extremely_long_content_length(self) -> None:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=3)
        connection.putrequest("POST", "/api/upload")
        connection.putheader("Content-Type", "application/octet-stream")
        connection.putheader("Content-Length", "9" * 5000)
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 411)
        self.assertEqual(response.getheader("Connection"), "close")
        response.read()
        connection.close()

    def test_upload_rejects_compression_and_zero_body(self) -> None:
        for headers, body, expected in (
            ({"Content-Type": "application/octet-stream", "Content-Encoding": "gzip"}, b"data", 415),
            ({"Content-Type": "application/octet-stream"}, b"", 400),
        ):
            with self.subTest(expected=expected):
                status, _response_headers, _response_body = self.request("POST", "/api/upload", body=body, headers=headers)
                self.assertEqual(status, expected)

    def test_no_cross_origin_access_control_header_is_returned(self) -> None:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=3)
        connection.request("GET", "/api/config", headers={"Origin": "https://attacker.example"})
        response = connection.getresponse()
        response.read()
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        connection.close()

    def test_unknown_routes_and_methods_are_rejected(self) -> None:
        status, _headers, body = self.request("GET", "/../../etc/passwd")
        self.assertEqual(status, 404)
        self.assertNotIn(b"root:", body)

        status, headers, _body = self.request("OPTIONS", "/api/config")
        self.assertEqual(status, 405)
        self.assertEqual(self.headers_dict(headers)["allow"], "GET, POST")

        status, _headers, _body = self.request("HEAD", "/")
        self.assertEqual(status, 405)

    def test_api_rejects_unexpected_query_parameters(self) -> None:
        status, _headers, _body = self.request("GET", "/api/config?anything=1")
        self.assertEqual(status, 400)
        status, _headers, _body = self.request("GET", "/api/ping?anything=1")
        self.assertEqual(status, 400)
        status, headers, _body = self.request("POST", "/api/upload?anything=1", body=b"a", headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(status, 400)
        self.assertEqual(self.headers_dict(headers)["connection"], "close")

    def test_chunked_requests_are_rejected_before_body_processing(self) -> None:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=3)
        connection.putrequest("POST", "/api/upload")
        connection.putheader("Transfer-Encoding", "chunked")
        connection.putheader("Content-Type", "application/octet-stream")
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 400)
        self.assertEqual(response.getheader("Connection"), "close")
        response.read()
        connection.close()

    def test_server_name_is_cleaned_before_exposure(self) -> None:
        server = BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            NetSpeedHandler,
            max_workers=1,
            public_name="  Lab\nserver\x00  ",
        )
        self.assertEqual(server.public_name, "Labserver")
        server.server_close()


class BoundedWorkerTest(unittest.TestCase):
    def test_busy_server_rejects_additional_connections(self) -> None:
        server = BoundedThreadingHTTPServer(("127.0.0.1", 0), NetSpeedHandler, max_workers=1)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        idle_client = socket.create_connection(server.server_address, timeout=2)
        try:
            deadline = time.monotonic() + 1
            while server._worker_slots._value != 0 and time.monotonic() < deadline:  # noqa: SLF001
                time.sleep(0.01)
            self.assertEqual(server._worker_slots._value, 0)  # noqa: SLF001
            connection = http.client.HTTPConnection(*server.server_address, timeout=2)
            connection.request("GET", "/api/ping")
            response = connection.getresponse()
            self.assertEqual(response.status, 503)
            self.assertEqual(response.getheader("Retry-After"), "2")
            response.read()
            connection.close()
        finally:
            idle_client.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
