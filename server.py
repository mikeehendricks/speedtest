#!/usr/bin/env python3
"""A small, dependency-free self-hosted network speed test server."""
from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
REVISION_FILE = APP_DIR / "REVISION"

MIB = 1024 * 1024
DEFAULT_MAX_DOWNLOAD_BYTES = 32 * MIB
DEFAULT_MAX_UPLOAD_BYTES = 4 * MIB
DEFAULT_MAX_WORKERS = 32
REQUEST_TIMEOUT_SECONDS = 45

STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}

SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    (
        "Content-Security-Policy",
        "default-src 'self'; base-uri 'none'; "
        "form-action 'self'; object-src 'none'; connect-src 'self'; "
        "frame-ancestors 'self' https://arena.ai https://*.arena.ai https://*.e2b.app; "
        "img-src 'self' data:; style-src 'self'; script-src 'self'",
    ),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("X-Permitted-Cross-Domain-Policies", "none"),
)

# A deterministic non-compressible-looking byte pattern. Test payloads are
# deliberately generated on demand; no large files or user-supplied paths are
# ever read from disk.
_PAYLOAD_BLOCK = bytes(range(256)) * 256


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise SystemExit(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise SystemExit(f"{name} must be between {minimum} and {maximum}")
    return value


def _clean_server_name(value: str) -> str:
    cleaned = "".join(char for char in value if char.isprintable()).strip()
    return cleaned[:60] or "Self-hosted server"


def _parse_ip_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(value.strip())
    except (AttributeError, ValueError):
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _client_ip_from_peer(peer_address: str, real_ip: str | None = None) -> str:
    peer = _parse_ip_address(peer_address)
    if peer is None:
        return "Unknown"
    # Only trust the proxy header for a loopback peer. The example Nginx config
    # sets this header while proxying to 127.0.0.1; arbitrary clients cannot
    # choose their displayed address when connecting directly to NetSpeed.
    if peer.is_loopback and real_ip:
        proxied = _parse_ip_address(real_ip)
        if proxied is not None:
            return str(proxied)
    return str(peer)


def _app_version() -> str:
    try:
        revision = REVISION_FILE.read_text(encoding="ascii").strip()
    except OSError:
        return "development"
    if re.fullmatch(r"[0-9a-f]{40}", revision):
        return revision[:7]
    return "unknown"


def _error_label(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Request failed"


class NetSpeedHandler(BaseHTTPRequestHandler):
    """HTTP API and fixed-allowlist static file handler."""

    protocol_version = "HTTP/1.1"
    server_version = "NetSpeed"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(REQUEST_TIMEOUT_SECONDS)

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError):
            # Client cancellations are normal at the end of a timed download.
            self.close_connection = True

    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, _format: str, *_args: object) -> None:
        # Do not retain client IPs, query parameters, or user-agent strings.
        try:
            path = urlsplit(self.path).path[:160]
        except (ValueError, AttributeError):
            path = "/"
        safe_path = "".join(ch for ch in path if ch.isprintable() and ch not in "\r\n")
        method = (self.command or "-")[:16]
        logging.info("%s %s", method, safe_path or "/")

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        # BaseHTTPRequestHandler does not decode chunked request bodies. Reject
        # them rather than risking request desynchronization behind a proxy.
        if self.headers.get_all("Transfer-Encoding"):
            self.close_connection = True
            self._send_json(400, {"error": "Transfer-Encoding is not supported"}, close=True)
            return False
        return True

    def handle_expect_100(self) -> bool:
        # Avoid sending a 100 response before an upload's size has been checked.
        self._send_json(417, {"error": "Expect requests are not supported"}, close=True)
        return False

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        del message, explain
        self._send_json(code, {"error": _error_label(code)}, close=True)

    def _send_json(
        self,
        status: int,
        payload: dict[str, object],
        *,
        close: bool = False,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        for name, value in extra_headers:
            self.send_header(name, value)
        if close:
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def _target(self) -> tuple[str, str] | None:
        try:
            target = urlsplit(self.path)
        except ValueError:
            self._send_json(400, {"error": "Invalid request target"}, close=True)
            return None
        if target.scheme or target.netloc or not target.path.startswith("/"):
            self._send_json(400, {"error": "Invalid request target"}, close=True)
            return None
        return target.path, target.query

    def _check_empty_body(self) -> bool:
        values = self.headers.get_all("Content-Length") or []
        if len(values) > 1:
            self._send_json(400, {"error": "Invalid Content-Length"}, close=True)
            return False
        if values:
            raw = values[0].strip()
            if not re.fullmatch(r"[0-9]+", raw) or raw.lstrip("0"):
                self._send_json(400, {"error": "This request must not include a body"}, close=True)
                return False
        return True

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if not self._check_empty_body():
            return
        target = self._target()
        if target is None:
            return
        path, query = target

        if path in STATIC_ROUTES:
            self._serve_static(path)
            return
        if path == "/api/config":
            if query:
                self._send_json(400, {"error": "Unexpected query parameters"})
                return
            real_ip_headers = self.headers.get_all("X-Real-IP") or []
            real_ip = real_ip_headers[0] if len(real_ip_headers) == 1 else None
            client_ip = _client_ip_from_peer(self.client_address[0], real_ip)
            version = _app_version()
            self._send_json(
                200,
                {
                    "name": self.server.public_name,  # type: ignore[attr-defined]
                    "maxDownloadBytes": self.server.max_download_bytes,  # type: ignore[attr-defined]
                    "maxUploadBytes": self.server.max_upload_bytes,  # type: ignore[attr-defined]
                    "parallelStreams": 4,
                    "clientIp": client_ip,
                    "version": version,
                },
                extra_headers=(
                    ("X-NetSpeed-Client-IP", client_ip),
                    ("X-NetSpeed-Version", version),
                ),
            )
            return
        if path == "/api/ping":
            if query:
                self._send_json(400, {"error": "Unexpected query parameters"})
                return
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            return
        if path == "/api/download":
            self._serve_download(query)
            return
        self._send_json(404, {"error": "Not found"})

    def _serve_static(self, route: str) -> None:
        filename, content_type = STATIC_ROUTES[route]
        try:
            body = (STATIC_DIR / filename).read_bytes()
        except OSError:
            logging.exception("Static asset is unavailable: %s", filename)
            self._send_json(500, {"error": "Application asset unavailable"}, close=True)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def _serve_download(self, query: str) -> None:
        try:
            params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        except ValueError:
            self._send_json(400, {"error": "Invalid download size"})
            return
        if (
            "bytes" not in params
            or set(params) - {"bytes", "nonce"}
            or len(params["bytes"]) != 1
        ):
            self._send_json(400, {"error": "Specify one bytes parameter"})
            return
        if "nonce" in params and (
            len(params["nonce"]) != 1
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", params["nonce"][0])
        ):
            self._send_json(400, {"error": "Invalid download nonce"})
            return
        raw_size = params["bytes"][0]
        if not re.fullmatch(r"[0-9]+", raw_size):
            self._send_json(400, {"error": "Invalid download size"})
            return
        if len(raw_size) > 16:
            self._send_json(413, {"error": "Download size exceeds the configured limit"})
            return
        size = int(raw_size, 10)
        limit = self.server.max_download_bytes  # type: ignore[attr-defined]
        if size < 1:
            self._send_json(400, {"error": "Download size must be positive"})
            return
        if size > limit:
            self._send_json(413, {"error": "Download size exceeds the configured limit"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Encoding", "identity")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Accept-Ranges", "none")
        self.end_headers()
        remaining = size
        try:
            while remaining:
                count = min(remaining, len(_PAYLOAD_BLOCK))
                self.wfile.write(_PAYLOAD_BLOCK[:count])
                remaining -= count
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            # Clients intentionally cancel streams at the end of a measurement.
            self.close_connection = True

    def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        target = self._target()
        if target is None:
            return
        path, query = target
        if path != "/api/upload":
            self._send_json(404, {"error": "Not found"}, close=True)
            return
        if query:
            self._send_json(400, {"error": "Unexpected query parameters"}, close=True)
            return

        length_values = self.headers.get_all("Content-Length") or []
        raw_length = length_values[0].strip() if len(length_values) == 1 else ""
        if len(length_values) != 1 or len(raw_length) > 20 or not re.fullmatch(r"[0-9]+", raw_length):
            self._send_json(411, {"error": "A valid Content-Length is required"}, close=True)
            return
        size = int(raw_length, 10)
        if size < 1:
            self._send_json(400, {"error": "Upload must not be empty"}, close=True)
            return
        limit = self.server.max_upload_bytes  # type: ignore[attr-defined]
        if size > limit:
            self._send_json(413, {"error": "Upload exceeds the configured limit"}, close=True)
            return
        content_types = self.headers.get_all("Content-Type") or []
        if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/octet-stream":
            self._send_json(415, {"error": "Content-Type must be application/octet-stream"}, close=True)
            return
        content_encodings = self.headers.get_all("Content-Encoding") or []
        if content_encodings and (len(content_encodings) != 1 or content_encodings[0].strip().lower() != "identity"):
            self._send_json(415, {"error": "Encoded uploads are not supported"}, close=True)
            return

        remaining = size
        try:
            while remaining:
                chunk = self.rfile.read(min(64 * 1024, remaining))
                if not chunk:
                    self._send_json(400, {"error": "Upload ended before Content-Length"}, close=True)
                    return
                remaining -= len(chunk)
        except (OSError, TimeoutError):
            self._send_json(408, {"error": "Upload timed out"}, close=True)
            return

        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.end_headers()

    def _method_not_allowed(self) -> None:
        self._send_json(
            405,
            {"error": "Method not allowed"},
            extra_headers=(("Allow", "GET, POST"),),
        )

    def do_HEAD(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_TRACE(self) -> None:  # noqa: N802
        self._method_not_allowed()


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server with a hard cap against unbounded client fan-out."""

    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler] = NetSpeedHandler,
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
        public_name: str = "Self-hosted server",
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        self._worker_slots = threading.BoundedSemaphore(max_workers)
        self.public_name = _clean_server_name(public_name)
        self.max_download_bytes = max_download_bytes
        self.max_upload_bytes = max_upload_bytes
        super().__init__(server_address, handler_class)

    def process_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        if not self._worker_slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\n"
                    b"Content-Length: 0\r\n"
                    b"Retry-After: 2\r\n"
                    b"X-Content-Type-Options: nosniff\r\n\r\n"
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            worker = threading.Thread(
                target=self.process_request_thread,
                args=(request, client_address),
                daemon=self.daemon_threads,
            )
            worker.start()
        except Exception:
            self._worker_slots.release()
            self.handle_error(request, client_address)
            self.shutdown_request(request)

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()

    def handle_error(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        del request, client_address
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionError, TimeoutError)):
            return
        logging.error("Unhandled NetSpeed request error", exc_info=True)


def build_server(
    host: str | None = None,
    port: int | None = None,
    *,
    public_name: str | None = None,
    max_workers: int | None = None,
) -> BoundedThreadingHTTPServer:
    """Build a server using environment-backed defaults; useful for tests too."""
    if host is None:
        host = os.environ.get("NETSPEED_HOST", "0.0.0.0")
    if port is None:
        port = _env_int("NETSPEED_PORT", 80, 1, 65535)
    if public_name is None:
        public_name = os.environ.get("NETSPEED_SERVER_NAME", "Self-hosted server")
    if max_workers is None:
        max_workers = _env_int("NETSPEED_MAX_WORKERS", DEFAULT_MAX_WORKERS, 1, 64)
    max_download = _env_int(
        "NETSPEED_MAX_DOWNLOAD_BYTES", DEFAULT_MAX_DOWNLOAD_BYTES, 1024, 256 * MIB
    )
    max_upload = _env_int("NETSPEED_MAX_UPLOAD_BYTES", DEFAULT_MAX_UPLOAD_BYTES, 1024, 64 * MIB)
    return BoundedThreadingHTTPServer(
        (host, port),
        NetSpeedHandler,
        max_workers=max_workers,
        public_name=public_name,
        max_download_bytes=max_download,
        max_upload_bytes=max_upload,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the NetSpeed self-hosted speed test")
    parser.add_argument("--host", default=os.environ.get("NETSPEED_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port",
        type=int,
        default=_env_int("NETSPEED_PORT", 80, 1, 65535),
        help="listening port (default: 80)",
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = build_server(args.host, args.port)
    logging.info("NetSpeed listening on %s:%d", args.host, args.port)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        logging.info("Stopping NetSpeed")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
