"""Pure-stdlib streaming swap-on-access reverse proxy for ``motel broker``.

Uses only Python 3.11+ standard library modules (``http.server``, ``http.client``, ``ssl``, ``sqlite3``,
``threading``). Zero third-party runtime dependencies.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import signal
import socket
import ssl
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from motel.broker.cabin_env import StreamSecretScrubber, scrub_secrets
from motel.broker.pool import AccountPool, AccountSlot
from motel.broker.store import Lease, LeaseStore

log = logging.getLogger("motel.broker.proxy")

DEFAULT_UPSTREAMS: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "codex_oauth": "https://chatgpt.com",
    "openai_api": "https://api.openai.com",
    "gemini_api": "https://generativelanguage.googleapis.com",
}

ALLOWED_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/v1/messages"): "anthropic",
    ("POST", "/v1/messages/count_tokens"): "anthropic",
    ("POST", "/backend-api/codex/responses"): "codex_oauth",
    ("GET", "/backend-api/codex/models"): "codex_oauth",
    ("POST", "/v1/responses"): "openai_api",
    ("POST", "/v1/chat/completions"): "openai_api",
    ("GET", "/v1/models"): "openai_api",
}

GEMINI_MODEL_ACTION_RE = re.compile(
    r"^[A-Za-z0-9._-]+:(generateContent|streamGenerateContent|countTokens|embedContent)$"
)

STRIP_REQUEST_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        # Compressed bodies would bypass secret scrubbing; http.client then sends identity.
        "accept-encoding",
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "chatgpt-account-id",
        "cookie",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "forwarded",
        "via",
    }
)

STRIP_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "set-cookie",
    }
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def is_clean_path(raw_path: str) -> bool:
    """Return True only for normalized origin-form paths with no traversal or control bytes."""
    if not raw_path or not raw_path.startswith("/"):
        return False
    lower = raw_path.lower()
    if any(seq in lower for seq in ("%2e", "%2f", "%5c", "%00")):
        return False
    decoded = unquote(raw_path)
    if ".." in raw_path or ".." in decoded:
        return False
    if "\\" in raw_path or "\\" in decoded or "//" in raw_path or "//" in decoded:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        return False
    return True


def match_provider(method: str, path: str) -> str | None:
    """Match ``(method, path)`` against the strict provider allowlist."""
    provider = ALLOWED_ROUTES.get((method, path))
    if provider:
        return provider
    if method == "GET" and path == "/v1beta/models":
        return "gemini_api"
    if method == "POST" and path.startswith("/v1beta/models/") and path.count("/") == 3:
        tail = path[len("/v1beta/models/") :]
        if GEMINI_MODEL_ACTION_RE.fullmatch(tail):
            return "gemini_api"
    return None


@dataclass
class BrokerConfig:
    """Runtime configuration for ``BrokerServer``."""

    db_path: Path = field(default_factory=lambda: Path(os.environ.get("MOTEL_BROKER_DB", "/var/lib/motel-broker/leases.db")))
    pool_path: Path = field(default_factory=lambda: Path(os.environ.get("MOTEL_BROKER_POOL", "/etc/motel-broker/pool.json")))
    audit_path: Path = field(
        default_factory=lambda: Path(os.environ.get("MOTEL_BROKER_AUDIT", "/var/lib/motel-broker/audit.jsonl"))
    )
    tls_cert: Path | None = field(
        default_factory=lambda: Path(os.environ.get("MOTEL_BROKER_TLS_CERT", "/etc/motel-broker/tls/server.crt"))
    )
    tls_key: Path | None = field(
        default_factory=lambda: Path(os.environ.get("MOTEL_BROKER_TLS_KEY", "/etc/motel-broker/tls/server.key"))
    )
    https_host: str = field(default_factory=lambda: os.environ.get("MOTEL_BROKER_HTTPS_HOST", "0.0.0.0"))
    https_port: int | None = field(default_factory=lambda: int(os.environ.get("MOTEL_BROKER_HTTPS_PORT", "443")))
    https_alt_port: int | None = field(default_factory=lambda: int(os.environ.get("MOTEL_BROKER_HTTPS_ALT_PORT", "8443")))
    loopback_port: int | None = field(default_factory=lambda: int(os.environ.get("MOTEL_BROKER_LOOPBACK_PORT", "8444")))
    upstreams: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_UPSTREAMS))
    connect_timeout: float = 15.0
    read_timeout: float = 600.0
    max_request_bytes: int = 16 * 1024 * 1024
    upstream_ssl_context: ssl.SSLContext | None = None


class BrokerRuntime:
    """Shared thread-safe runtime state across broker listeners."""

    def __init__(self, config: BrokerConfig) -> None:
        self.config = config
        self.store = LeaseStore(config.db_path)
        self.store.init()
        self.pool = AccountPool(config.pool_path)
        self._cabin_lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self._cabin_inflight: dict[str, int] = defaultdict(int)
        self._cabin_rpm: dict[str, deque[float]] = defaultdict(deque)
        self._total_inflight: int = 0

    @property
    def total_inflight(self) -> int:
        with self._cabin_lock:
            return self._total_inflight

    def acquire_cabin(self, lease: Lease) -> str | None:
        now = time.time()
        with self._cabin_lock:
            q = self._cabin_rpm[lease.cabin_id]
            cutoff = now - 60.0
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= lease.rpm:
                return "cabin_rpm_exceeded"
            if self._cabin_inflight[lease.cabin_id] >= lease.max_concurrency:
                return "cabin_concurrency_exceeded"
            q.append(now)
            self._cabin_inflight[lease.cabin_id] += 1
            self._total_inflight += 1
            return None

    def release_cabin(self, cabin_id: str) -> None:
        with self._cabin_lock:
            self._cabin_inflight[cabin_id] = max(0, self._cabin_inflight[cabin_id] - 1)
            self._total_inflight = max(0, self._total_inflight - 1)

    def write_audit(self, record: dict[str, Any]) -> None:
        try:
            line = json.dumps(record, separators=(",", ":")) + "\n"
            with self._audit_lock:
                self.config.audit_path.parent.mkdir(parents=True, exist_ok=True)
                with self.config.audit_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        except OSError:
            pass

    def health_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "active_leases": self.store.active_count(),
            "inflight_requests": self.total_inflight,
            "pool": self.pool.summary(),
        }


class _BrokerHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        runtime: BrokerRuntime,
        tls_context: ssl.SSLContext | None = None,
    ) -> None:
        self.runtime = runtime
        self.tls_context = tls_context
        super().__init__(server_address, handler_cls)

    def process_request_thread(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        # Handshake in the worker so an idle peer cannot stall accept() or shutdown().
        if self.tls_context is not None:
            try:
                request.settimeout(self.runtime.config.connect_timeout)
                request = self.tls_context.wrap_socket(request, server_side=True)
                request.settimeout(self.runtime.config.read_timeout)
            except OSError:
                self.close_request(request)
                return
        super().process_request_thread(request, client_address)


class _BodyTooLarge(Exception):
    pass


class _BadBody(Exception):
    pass


class _ClientDisconnected(Exception):
    """A write to the cabin client failed (BrokenPipe/ConnectionReset on our side of the socket)."""


class _UpstreamTruncated(Exception):
    """The upstream closed before sending the full Content-Length body."""


def _watch_lease(
    store: LeaseStore, lease: Lease, upstream: socket.socket, done: threading.Event, inactive: threading.Event
) -> None:
    # Event.wait uses a relative timeout, independent of wall-clock changes.
    while not done.wait(min(2.0, lease.expires_at - time.time())):
        if time.time() >= lease.expires_at or not store.is_active(lease.id):
            inactive.set()
            try:
                upstream.shutdown(socket.SHUT_RDWR)  # Interrupt even a silent long poll.
            except OSError:
                pass  # Already closed.
            return


class _BrokerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _BrokerHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never write raw request lines or headers to stderr.
        return

    def _client_out(self, data: bytes | None = None) -> None:
        """Write to the client (or flush when data is None); map client socket errors to _ClientDisconnected."""
        try:
            if data is not None:
                self.wfile.write(data)
            else:
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise _ClientDisconnected() from exc

    def _abort_client_stream(self) -> None:
        """Drop the client connection without a terminating chunk so the body is visibly incomplete."""
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _send_json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _extract_client_token(self, query: str) -> str:
        auth = self.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        api_key = (self.headers.get("x-api-key") or "").strip()
        if api_key:
            return api_key
        goog_key = (self.headers.get("x-goog-api-key") or "").strip()
        if goog_key:
            return goog_key
        if query:
            for k, v in parse_qsl(query, keep_blank_values=True):
                if k == "key" and v.strip().startswith("oa_cred_"):
                    return v.strip()
        return ""

    def _read_request_body(self, limit: int) -> bytes:
        te = (self.headers.get("transfer-encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(65536)
                if not line:
                    raise _BadBody("truncated chunked body")
                size_str = line.split(b";", 1)[0].strip()
                try:
                    size = int(size_str, 16)
                except ValueError:
                    raise _BadBody("invalid chunk size") from None
                if size < 0:
                    raise _BadBody("negative chunk size")
                if size == 0:
                    # Consume trailing headers until CRLF.
                    while True:
                        trailer = self.rfile.readline(65536)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += size
                if total > limit:
                    raise _BodyTooLarge()
                data = self.rfile.read(size)
                if len(data) != size:
                    raise _BadBody("truncated chunk payload")
                crlf = self.rfile.read(2)
                if crlf not in (b"\r\n", b"\n"):
                    raise _BadBody("missing chunk CRLF")
                chunks.append(data)
            return b"".join(chunks)

        raw_cl = self.headers.get("content-length")
        if raw_cl is None:
            return b""
        try:
            length = int(raw_cl.strip())
        except ValueError:
            raise _BadBody("invalid content-length") from None
        if length < 0:
            raise _BadBody("negative content-length")
        if length > limit:
            raise _BodyTooLarge()
        return self.rfile.read(length) if length else b""

    def _open_upstream(self, upstream_base: str) -> tuple[http.client.HTTPConnection, str]:
        parsed = urlsplit(upstream_base)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        if not host:
            raise ValueError("missing upstream host")
        rt = self.server.runtime
        if scheme == "https":
            port = parsed.port or 443
            ctx = rt.config.upstream_ssl_context or ssl.create_default_context()
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                port,
                timeout=rt.config.connect_timeout,
                context=ctx,
            )
        elif scheme == "http":
            if host not in LOOPBACK_HOSTS:
                raise ValueError(f"plain http upstream refused for non-loopback host {host!r}")
            port = parsed.port or 80
            conn = http.client.HTTPConnection(host, port, timeout=rt.config.connect_timeout)
        else:
            raise ValueError(f"unsupported upstream scheme {scheme!r}")
        base_path = parsed.path.rstrip("/")
        return conn, base_path

    def _handle_any(self) -> None:
        started = time.monotonic()
        rt = self.server.runtime
        client_ip = self.client_address[0] if self.client_address else "unknown"
        method = self.command.upper()
        raw_target = self.path or ""

        # Reject CONNECT and absolute-URI proxy requests immediately.
        if method == "CONNECT" or not raw_target.startswith("/"):
            self._send_json(403, {"error": "route_not_allowed"})
            return

        raw_path, _, raw_query = raw_target.partition("?")

        # Loopback-only health endpoint.
        if method == "GET" and raw_path == "/healthz":
            if client_ip not in ("127.0.0.1", "::1"):
                self._send_json(403, {"error": "forbidden"})
                return
            self._send_json(200, rt.health_payload())
            return

        # 1. Path hygiene & exact allowlist BEFORE auth or upstream.
        if not is_clean_path(raw_path):
            self._send_json(403, {"error": "route_not_allowed"})
            return

        provider = match_provider(method, raw_path)
        if not provider:
            self._send_json(403, {"error": "route_not_allowed"})
            return

        # 2. Lease validation.
        token = self._extract_client_token(raw_query)
        lease = rt.store.lookup(token)
        if not lease:
            self._send_json(401, {"error": "invalid_or_expired_lease"})
            return

        if lease.allowed_ip and lease.allowed_ip != client_ip:
            rt.write_audit(
                {
                    "ts": round(time.time(), 3),
                    "cabin_id": lease.cabin_id,
                    "ip": client_ip,
                    "provider": provider,
                    "path": raw_path,
                    "status": 403,
                    "error": "ip_mismatch",
                }
            )
            self._send_json(403, {"error": "lease_ip_mismatch"})
            return

        if not lease.allows_provider(provider):
            self._send_json(403, {"error": "provider_not_allowed_for_lease"})
            return

        # 3. Read request body before acquiring pool slot.
        try:
            body = self._read_request_body(rt.config.max_request_bytes)
        except _BodyTooLarge:
            self._send_json(413, {"error": "request_too_large"})
            return
        except _BadBody:
            self._send_json(400, {"error": "malformed_request_body"})
            return

        # 4. Per-cabin concurrency and 60s sliding-window RPM limits.
        limit_err = rt.acquire_cabin(lease)
        if limit_err:
            retry_after = "5" if "rpm" in limit_err else "2"
            self._send_json(429, {"error": limit_err}, headers={"Retry-After": retry_after})
            return

        slot: AccountSlot | None = None
        conn: http.client.HTTPConnection | None = None
        status_code = 502
        headers_sent = False
        done = threading.Event()
        inactive = threading.Event()
        upstream_resp = None
        try:
            acquired = rt.pool.acquire(provider)
            if acquired[0] is None:
                reason = str(acquired[1])
                code = 429 if reason == "upstream_pool_saturated" else 503
                hdrs = {"Retry-After": "3"} if code == 429 else None
                rt.write_audit(
                    {
                        "ts": round(time.time(), 3),
                        "cabin_id": lease.cabin_id,
                        "ip": client_ip,
                        "provider": provider,
                        "path": raw_path,
                        "status": code,
                        "error": reason,
                    }
                )
                self._send_json(code, {"error": reason}, headers=hdrs)
                return

            slot, auth_headers = acquired
            secret_values = AccountSlot.extract_secret_values(auth_headers)
            rt.store.touch(lease.id)

            # Build sanitized upstream headers, including dynamic Connection hop-by-hop headers.
            conn_hdr = self.headers.get("connection", "")
            hop_headers = {h.strip().lower() for h in conn_hdr.split(",") if h.strip()}
            fwd_headers: dict[str, str] = {}
            for k, v in self.headers.items():
                kl = k.lower()
                if kl in STRIP_REQUEST_HEADERS or kl in hop_headers or kl.startswith("x-forwarded-"):
                    continue
                fwd_headers[k] = v
            fwd_headers.update(auth_headers)
            if body or method in ("POST", "PUT", "PATCH"):
                fwd_headers["Content-Length"] = str(len(body))
            fwd_headers["Connection"] = "close"

            # Strip client placeholder ?key= for Gemini so only x-goog-api-key reaches Google.
            if provider == "gemini_api" and raw_query:
                q_pairs = [(k, v) for k, v in parse_qsl(raw_query, keep_blank_values=True) if k != "key"]
                fwd_query = urlencode(q_pairs)
            else:
                fwd_query = raw_query

            upstream_base = rt.config.upstreams[provider]
            conn, base_path = self._open_upstream(upstream_base)
            target = f"{base_path}{raw_path}" + (f"?{fwd_query}" if fwd_query else "")
            conn.request(method, target, body=body if body else None, headers=fwd_headers)
            if conn.sock is not None:
                conn.sock.settimeout(rt.config.read_timeout)
                # getresponse() can detach the socket when the upstream sends Connection: close.
                threading.Thread(
                    target=_watch_lease, args=(rt.store, lease, conn.sock, done, inactive), daemon=True
                ).start()
            upstream_resp = conn.getresponse()
            status_code = upstream_resp.status

            # Sanitize upstream response headers (and scrub any reflected upstream secret).
            resp_conn_hdr = upstream_resp.getheader("connection") or ""
            resp_hop = {h.strip().lower() for h in resp_conn_hdr.split(",") if h.strip()}
            no_body = method == "HEAD" or status_code in (204, 304) or (100 <= status_code < 200)

            # Defense in depth: never relay an encoded body the scrubber cannot inspect.
            content_encoding = (upstream_resp.getheader("content-encoding") or "").strip().lower()
            if not no_body and content_encoding not in ("", "identity"):
                rt.write_audit(
                    {
                        "ts": round(time.time(), 3),
                        "cabin_id": lease.cabin_id,
                        "ip": client_ip,
                        "provider": provider,
                        "account": slot.name,
                        "path": raw_path,
                        "status": 502,
                        "upstream_status": status_code,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                        "error": "upstream_encoded_body",
                    }
                )
                self._send_json(502, {"error": "upstream_encoded_body"})
                return

            self.send_response(status_code, upstream_resp.reason)
            for k, v in upstream_resp.getheaders():
                kl = k.lower()
                if kl in STRIP_RESPONSE_HEADERS or kl in resp_hop:
                    continue
                clean_v = scrub_secrets(v.encode("latin-1", errors="ignore"), secret_values).decode(
                    "latin-1", errors="ignore"
                )
                self.send_header(k, clean_v)

            if no_body:
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                headers_sent = True
                try:
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError) as exc:
                    raise _ClientDisconnected() from exc
                self.close_connection = True
                upstream_resp.read()
            else:
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                headers_sent = True
                try:
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError) as exc:
                    raise _ClientDisconnected() from exc
                self.close_connection = True

                scrubber = StreamSecretScrubber(secret_values)
                read_fn = getattr(upstream_resp, "read1", upstream_resp.read)
                while True:
                    chunk = read_fn(8192)
                    if inactive.is_set() or time.time() >= lease.expires_at:
                        inactive.set()
                        raise ConnectionAbortedError  # Skip the scrubber tail and final zero chunk.
                    if not chunk:
                        break
                    cleaned = scrubber.feed(chunk)
                    if cleaned:
                        self._client_out(f"{len(cleaned):x}\r\n".encode("ascii"))
                        self._client_out(cleaned)
                        self._client_out(b"\r\n")
                        self._client_out()
                # read1 returns b"" (no exception) when a Content-Length body is cut short.
                if upstream_resp.length:
                    raise _UpstreamTruncated()
                tail = scrubber.flush()
                if tail:
                    self._client_out(f"{len(tail):x}\r\n".encode("ascii"))
                    self._client_out(tail)
                    self._client_out(b"\r\n")
                self._client_out(b"0\r\n\r\n")
                self._client_out()

            rt.write_audit(
                {
                    "ts": round(time.time(), 3),
                    "cabin_id": lease.cabin_id,
                    "ip": client_ip,
                    "provider": provider,
                    "account": slot.name,
                    "path": raw_path,
                    "status": status_code,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                }
            )
        except _ClientDisconnected:
            rt.write_audit(
                {
                    "ts": round(time.time(), 3),
                    "cabin_id": lease.cabin_id,
                    "ip": client_ip,
                    "provider": provider,
                    "account": slot.name if slot else None,
                    "path": raw_path,
                    "status": status_code,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                    "error": "client_disconnected",
                }
            )
        except Exception as exc:
            if inactive.is_set():
                error = "lease_revoked_midstream"
                self.close_connection = True
            else:
                error = "upstream_truncated" if isinstance(exc, _UpstreamTruncated) else type(exc).__name__
                status_code = 502
                log.warning("Upstream error cabin=%s provider=%s err=%s", lease.cabin_id, provider, error)
            rt.write_audit(
                {
                    "ts": round(time.time(), 3),
                    "cabin_id": lease.cabin_id,
                    "ip": client_ip,
                    "provider": provider,
                    "account": slot.name if slot else None,
                    "path": raw_path,
                    "status": status_code,
                    "latency_ms": int((time.monotonic() - started) * 1000),
                    "error": error,
                }
            )
            if error == "lease_revoked_midstream":
                self._abort_client_stream()
            elif headers_sent:
                # A status line is already on the wire: never inject a second response into the body,
                # and never send the terminating chunk; drop the connection so the client sees truncation.
                self._abort_client_stream()
            else:
                try:
                    self._send_json(502, {"error": "upstream_unavailable"})
                except OSError:
                    pass
        finally:
            done.set()
            if upstream_resp is not None:
                try:
                    upstream_resp.close()
                except OSError:
                    pass
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            if slot is not None:
                rt.pool.release(slot)
            rt.release_cabin(lease.cabin_id)

    do_GET = _handle_any
    do_POST = _handle_any
    do_PUT = _handle_any
    do_DELETE = _handle_any
    do_PATCH = _handle_any
    do_HEAD = _handle_any
    do_OPTIONS = _handle_any
    do_CONNECT = _handle_any


class BrokerServer:
    """Multi-listener stdlib broker server (HTTPS :443, optional HTTPS alt :8443, loopback HTTP :8444)."""

    def __init__(self, config: BrokerConfig) -> None:
        self.config = config
        self.runtime = BrokerRuntime(config)
        self._servers: list[tuple[str, _BrokerHTTPServer]] = []
        self._threads: list[threading.Thread] = []
        self._started = False
        self._stop_event = threading.Event()
        self.https_ports: list[int] = []
        self.loopback_port: int | None = None

    def start(self) -> None:
        if self._started:
            return
        cfg = self.config
        self._servers = []
        self._threads = []
        self.https_ports = []
        self.loopback_port = None

        tls_ready = bool(cfg.tls_cert and cfg.tls_key and cfg.tls_cert.is_file() and cfg.tls_key.is_file())
        if tls_ready:
            raw_ports = [p for p in (cfg.https_port, cfg.https_alt_port) if p is not None and p >= 0]
            seen_ports: list[int] = []
            for port in raw_ports:
                if port == 0 or port not in seen_ports:
                    seen_ports.append(port)
            for port in seen_ports:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.load_cert_chain(certfile=str(cfg.tls_cert), keyfile=str(cfg.tls_key))
                srv = _BrokerHTTPServer((cfg.https_host, port), _BrokerHandler, self.runtime, tls_context=ctx)
                bound_port = int(srv.server_address[1])
                self.https_ports.append(bound_port)
                self._servers.append((f"https:{cfg.https_host}:{bound_port}", srv))
                log.info("Starting HTTPS broker on %s:%d", cfg.https_host, bound_port)
        elif cfg.https_port is not None or cfg.https_alt_port is not None:
            log.warning("TLS cert/key not found at %s / %s; skipping HTTPS listener", cfg.tls_cert, cfg.tls_key)

        if cfg.loopback_port is not None and cfg.loopback_port >= 0:
            srv = _BrokerHTTPServer(("127.0.0.1", cfg.loopback_port), _BrokerHandler, self.runtime)
            bound_port = int(srv.server_address[1])
            self.loopback_port = bound_port
            self._servers.append((f"http:127.0.0.1:{bound_port}", srv))
            log.info("Starting loopback HTTP broker on 127.0.0.1:%d", bound_port)

        if not self._servers:
            raise RuntimeError("no broker listeners configured (provide TLS cert/key or a loopback port)")

        for label, srv in self._servers:
            thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, name=f"broker-{label}", daemon=True)
            thread.start()
            self._threads.append(thread)
        self._started = True

    def stop(self) -> None:
        if not self._started:
            return
        self._stop_event.set()
        for _label, srv in self._servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        for thread in self._threads:
            thread.join(timeout=3.0)
        self._servers = []
        self._threads = []
        self._started = False

    def serve_forever(self) -> None:
        """Start all listeners and block until SIGINT/SIGTERM or ``stop()``."""
        self.start()
        prev_int = None
        prev_term = None
        if threading.current_thread() is threading.main_thread():
            def _handle_sig(_signum: int, _frame: Any) -> None:
                self._stop_event.set()

            prev_int = signal.signal(signal.SIGINT, _handle_sig)
            prev_term = signal.signal(signal.SIGTERM, _handle_sig)
        try:
            while not self._stop_event.is_set():
                self._stop_event.wait(0.5)
        finally:
            if threading.current_thread() is threading.main_thread():
                if prev_int is not None:
                    signal.signal(signal.SIGINT, prev_int)
                if prev_term is not None:
                    signal.signal(signal.SIGTERM, prev_term)
            self.stop()
