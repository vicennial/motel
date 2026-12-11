"""End-to-end loopback tests for ``motel.broker.proxy`` (swap-on-access, streaming, guards, redaction)."""

from __future__ import annotations

import gzip
import http.client
import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from motel.broker.proxy import BrokerConfig, BrokerServer, is_clean_path, match_provider
from motel.broker.store import LeaseStore


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received: list[dict] = []
    slow_gate: threading.Event | None = None

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _record_and_reply(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        hdrs = {k.lower(): v for k, v in self.headers.items()}
        self.__class__.received.append({"method": self.command, "path": self.path, "headers": hdrs, "body": body})

        # Slow hold endpoint for concurrency testing.
        if self.headers.get("x-test-slow") == "1" and self.__class__.slow_gate is not None:
            self.__class__.slow_gate.wait(timeout=5.0)

        # SSE chunked streaming test.
        stream = self.headers.get("x-test-stream")
        if stream in ("1", "slow", "idle"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Set-Cookie", "upstream_sid=should_be_stripped")
            self.end_headers()
            if stream in ("slow", "idle"):
                part = b"data: " + b"x" * 128 + b"\n\n"
                try:
                    for _ in range(50):
                        self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                        if stream == "idle":
                            # Wait for the broker to close the upstream socket.
                            self.connection.settimeout(5)
                            self.connection.recv(1)
                            return
                        time.sleep(0.2)
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass  # The broker aborted the stream.
                return
            for part in (b"data: chunk-1\n\n", b"data: chunk-2\n\n"):
                self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return

        # Reflected upstream secret test (split across chunks to verify StreamSecretScrubber).
        if self.headers.get("x-test-echo-secret") == "1":
            leaked = hdrs.get("authorization", "") or hdrs.get("x-api-key", "") or hdrs.get("x-goog-api-key", "")
            secret = leaked.split()[-1] if leaked else ""
            mid = len(secret) // 2
            self.send_response(500)
            self.send_header("Content-Type", "text/plain")
            self.send_header("X-Echo", f"hdr-{secret}-end")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (f"before-{secret[:mid]}".encode(), f"{secret[mid:]}-after".encode()):
                self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return

        # Compressed echo of the injected secret: gzip when requested, or always if x-test-force-gzip.
        if self.headers.get("x-test-gzip-echo") == "1":
            leaked = hdrs.get("authorization", "")
            reply = f"error: bad token {leaked.split()[-1] if leaked else ''}".encode()
            want_gzip = "gzip" in hdrs.get("accept-encoding", "") or self.headers.get("x-test-force-gzip") == "1"
            self.send_response(401)
            self.send_header("Content-Type", "text/plain")
            if want_gzip:
                reply = gzip.compress(reply)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
            return

        # Truncated upstream bodies: short Content-Length, or chunked without the 0-chunk.
        if self.headers.get("x-test-truncate") == "content-length":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b'{"partial"')
            self.wfile.flush()
            self.close_connection = True
            return
        if self.headers.get("x-test-truncate") == "chunked":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            part = b"data: chunk-1\n\n"
            self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
            self.wfile.flush()
            self.close_connection = True
            return

        # Redirect test (must NOT be followed by the broker).
        if self.headers.get("x-test-redirect") == "1":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/never-follow")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        reply = json.dumps({"ok": True, "path": self.path, "seen_auth": hdrs.get("authorization") or hdrs.get("x-api-key") or hdrs.get("x-goog-api-key")}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.send_header("Set-Cookie", "bad=1")
        self.end_headers()
        self.wfile.write(reply)

    do_GET = _record_and_reply
    do_POST = _record_and_reply


@pytest.fixture()
def broker_env(tmp_path):
    class Handler(_MockUpstreamHandler):
        received: list[dict] = []
        slow_gate = threading.Event()

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    up_port = upstream.server_address[1]
    up_thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    up_thread.start()
    up_url = f"http://127.0.0.1:{up_port}"

    # Create synthetic credential files (no real secret patterns).
    claude_tok = tmp_path / "claude.tok"
    claude_tok.write_text("real-claude-oauth-val", encoding="utf-8")
    codex_json = tmp_path / "codex.json"
    codex_json.write_text(json.dumps({"tokens": {"access_token": "real-codex-jwt-val", "account_id": "acct-42"}}), encoding="utf-8")
    openai_key = tmp_path / "openai.key"
    openai_key.write_text("real-openai-key-val", encoding="utf-8")
    gemini_key = tmp_path / "gemini.key"
    gemini_key.write_text("real-gemini-key-val", encoding="utf-8")

    pool_file = tmp_path / "pool.json"
    pool_file.write_text(
        json.dumps(
            {
                "accounts": [
                    {"name": "claude-1", "provider": "anthropic", "kind": "anthropic_oauth", "priority": 10, "max_concurrent": 4, "token_file": str(claude_tok)},
                    {"name": "codex-1", "provider": "codex_oauth", "kind": "codex_oauth", "priority": 10, "max_concurrent": 4, "cred_file": str(codex_json)},
                    {"name": "openai-1", "provider": "openai_api", "kind": "openai_api_key", "priority": 50, "max_concurrent": 4, "token_file": str(openai_key)},
                    {"name": "gemini-1", "provider": "gemini_api", "kind": "gemini_api_key", "priority": 10, "max_concurrent": 4, "token_file": str(gemini_key)},
                ]
            }
        ),
        encoding="utf-8",
    )

    cfg = BrokerConfig(
        db_path=tmp_path / "leases.db",
        pool_path=pool_file,
        audit_path=tmp_path / "audit.jsonl",
        tls_cert=None,
        tls_key=None,
        https_port=None,
        https_alt_port=None,
        loopback_port=0,
        upstreams={
            "anthropic": up_url,
            "codex_oauth": up_url,
            "openai_api": up_url,
            "gemini_api": up_url,
        },
    )
    server = BrokerServer(cfg)
    server.start()
    try:
        yield server, Handler, tmp_path
    finally:
        Handler.slow_gate.set()
        server.stop()
        upstream.shutdown()
        upstream.server_close()


def _req(port: int, method: str, target: str, headers: dict[str, str] | None = None, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, target, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


def test_idle_tls_peer_does_not_block_listener(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("openssl is required to generate a test certificate")
    cert = tmp_path / "server.crt"
    key = tmp_path / "server.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
            "-keyout", str(key), "-out", str(cert),
        ],
        check=True,
        capture_output=True,
    )
    cfg = BrokerConfig(
        db_path=tmp_path / "leases.db",
        pool_path=tmp_path / "pool.json",
        audit_path=tmp_path / "audit.jsonl",
        tls_cert=cert,
        tls_key=key,
        https_host="127.0.0.1",
        https_port=0,
        https_alt_port=None,
        loopback_port=None,
    )
    ctx = ssl.create_default_context(cafile=str(cert))
    ctx.check_hostname = False  # Connect by loopback IP to the localhost certificate.
    server = BrokerServer(cfg)
    server.start()
    try:
        port = server.https_ports[0]
        with socket.create_connection((cfg.https_host, port), timeout=3):
            with closing(http.client.HTTPSConnection(cfg.https_host, port, timeout=3, context=ctx)) as conn:
                started = time.monotonic()
                conn.request("GET", "/v1/models")
                with conn.getresponse() as response:
                    assert response.status == 401
                    assert time.monotonic() - started < 3
    finally:
        server.stop()


def test_path_hygiene_and_route_matching():
    assert is_clean_path("/v1/messages")
    assert not is_clean_path("/v1/../messages")
    assert not is_clean_path("/v1/%2e%2e/messages")
    assert not is_clean_path("/v1//messages")
    assert not is_clean_path("http://evil.example/v1/messages")

    assert match_provider("POST", "/v1/messages") == "anthropic"
    assert match_provider("POST", "/backend-api/codex/responses") == "codex_oauth"
    assert match_provider("POST", "/v1/responses") == "openai_api"
    assert match_provider("GET", "/v1beta/models") == "gemini_api"
    assert match_provider("POST", "/v1beta/models/gemini-2.5-flash:streamGenerateContent") == "gemini_api"
    assert match_provider("POST", "/v1beta/models/gemini-2.5-flash:deleteModel") is None
    assert match_provider("DELETE", "/v1/messages") is None


def test_swap_all_providers_streaming_and_audit_clean(broker_env):
    server, handler, tmp_path = broker_env
    port = server.loopback_port
    issued = server.runtime.store.issue("cabin-1", ttl_seconds=600)
    tok = issued.token

    # 1. Anthropic OAuth swap + cookie/X-Forwarded stripping + Set-Cookie stripping.
    status, hdrs, body = _req(
        port,
        "POST",
        "/v1/messages",
        headers={
            "Authorization": f"Bearer {tok}",
            "Cookie": "client_secret=abc",
            "X-Forwarded-For": "203.0.113.99",
            "Anthropic-Version": "2023-06-01",
            "Content-Type": "application/json",
        },
        body=b'{"model":"claude-sonnet"}',
    )
    assert status == 200
    assert "Set-Cookie" not in hdrs
    last = handler.received[-1]
    assert last["headers"]["authorization"] == "Bearer real-claude-oauth-val"
    assert "cookie" not in last["headers"]
    assert "x-forwarded-for" not in last["headers"]
    assert last["headers"]["anthropic-version"] == "2023-06-01"
    # Note: our test upstream echoed seen_auth in JSON, so broker scrubbed it!
    assert b"real-claude-oauth-val" not in body
    assert b"<REDACTED_SECRET>" in body

    # 2. Codex OAuth swap injects chatgpt-account-id and replaces client placeholder.
    status, _hdrs, _body = _req(
        port,
        "POST",
        "/backend-api/codex/responses",
        headers={"Authorization": f"Bearer {tok}", "ChatGPT-Account-Id": "forged"},
        body=b"{}",
    )
    assert status == 200
    last = handler.received[-1]
    assert last["headers"]["authorization"] == "Bearer real-codex-jwt-val"
    assert last["headers"]["chatgpt-account-id"] == "acct-42"

    # 3. Gemini API accepts ?key=oa_cred_... and strips ?key= before forwarding while injecting x-goog-api-key.
    status, _hdrs, _body = _req(
        port,
        "POST",
        f"/v1beta/models/gemini-2.5-flash:generateContent?key={tok}&alt=sse",
        body=b"{}",
    )
    assert status == 200
    last = handler.received[-1]
    assert last["headers"]["x-goog-api-key"] == "real-gemini-key-val"
    assert "key=" not in last["path"]
    assert "alt=sse" in last["path"]

    # 4. SSE streaming passthrough works end-to-end.
    status, hdrs, body = _req(
        port,
        "POST",
        "/v1/messages",
        headers={"Authorization": f"Bearer {tok}", "X-Test-Stream": "1"},
        body=b"{}",
    )
    assert status == 200
    assert body == b"data: chunk-1\n\ndata: chunk-2\n\n"
    assert "Set-Cookie" not in hdrs

    # 5. Split-chunk reflected secret scrubbing in both headers and body.
    status, hdrs, body = _req(
        port,
        "POST",
        "/v1/messages",
        headers={"Authorization": f"Bearer {tok}", "X-Test-Echo-Secret": "1"},
        body=b"{}",
    )
    assert status == 500
    assert b"real-claude-oauth-val" not in body
    assert b"before-<REDACTED_SECRET>-after" == body
    assert "real-claude-oauth-val" not in hdrs.get("X-Echo", "")

    # 6. Redirect is NOT followed.
    status, hdrs, _body = _req(
        port,
        "POST",
        "/v1/messages",
        headers={"Authorization": f"Bearer {tok}", "X-Test-Redirect": "1"},
        body=b"{}",
    )
    assert status == 302
    assert hdrs.get("Location") == "http://127.0.0.1:1/never-follow"

    # 7. Audit log has zero raw secrets or lease tokens.
    audit_text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert tok not in audit_text
    assert "real-claude-oauth-val" not in audit_text
    assert "real-codex-jwt-val" not in audit_text
    assert "real-gemini-key-val" not in audit_text
    records = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
    assert len(records) >= 5
    assert records[0]["cabin_id"] == "cabin-1"


def test_security_guards_limits_and_instant_revocation(broker_env):
    server, handler, _tmp_path = broker_env
    port = server.loopback_port

    # Loopback /healthz works.
    status, _hdrs, body = _req(port, "GET", "/healthz")
    assert status == 200
    health = json.loads(body)
    assert health["ok"] is True
    assert health["pool"]["anthropic"]["ready"] == 1

    # Disallowed routes / traversal / CONNECT are rejected 403 before auth.
    for method, target in (
        ("GET", "/etc/passwd"),
        ("POST", "/v1/../v1/messages"),
        ("POST", "/v1/%2e%2e/messages"),
        ("GET", "/v1/messages"),
        ("CONNECT", "example.com:443"),
    ):
        status, _hdrs, _body = _req(port, method, target)
        assert status == 403, (method, target, status)

    # Missing or bogus token -> 401.
    status, _hdrs, _body = _req(port, "POST", "/v1/messages", body=b"{}")
    assert status == 401

    # IP lock mismatch -> 403 (client is 127.0.0.1).
    locked = server.runtime.store.issue("cabin-ip", ttl_seconds=600, allowed_ip="203.0.113.55")
    status, _hdrs, body = _req(port, "POST", "/v1/messages", headers={"Authorization": f"Bearer {locked.token}"}, body=b"{}")
    assert status == 403
    assert json.loads(body)["error"] == "lease_ip_mismatch"

    # Pool restriction -> 403.
    only_codex = server.runtime.store.issue("cabin-codex", ttl_seconds=600, pool="codex_oauth")
    status, _hdrs, body = _req(port, "POST", "/v1/messages", headers={"Authorization": f"Bearer {only_codex.token}"}, body=b"{}")
    assert status == 403
    assert json.loads(body)["error"] == "provider_not_allowed_for_lease"

    # Concurrency limit -> 429 + Retry-After.
    conc_lease = server.runtime.store.issue("cabin-conc", ttl_seconds=600, max_concurrency=1, rpm=60)
    handler.slow_gate.clear()
    first_result: list[int] = []

    def _slow_call():
        st, _, _ = _req(
            port,
            "POST",
            "/v1/messages",
            headers={"Authorization": f"Bearer {conc_lease.token}", "X-Test-Slow": "1"},
            body=b"{}",
        )
        first_result.append(st)

    t = threading.Thread(target=_slow_call, daemon=True)
    t.start()
    # Wait until the slow request is inflight.
    deadline = time.monotonic() + 3.0
    while server.runtime.total_inflight < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.runtime.total_inflight == 1

    status, hdrs, body = _req(port, "POST", "/v1/messages", headers={"Authorization": f"Bearer {conc_lease.token}"}, body=b"{}")
    assert status == 429
    assert hdrs.get("Retry-After") == "2"
    assert json.loads(body)["error"] == "cabin_concurrency_exceeded"

    handler.slow_gate.set()
    t.join(timeout=3.0)
    assert first_result == [200]

    # RPM limit -> 429 + Retry-After.
    rpm_lease = server.runtime.store.issue("cabin-rpm", ttl_seconds=600, max_concurrency=4, rpm=2)
    assert _req(port, "POST", "/v1/messages", headers={"Authorization": f"Bearer {rpm_lease.token}"}, body=b"{}")[0] == 200
    assert _req(port, "POST", "/v1/messages", headers={"Authorization": f"Bearer {rpm_lease.token}"}, body=b"{}")[0] == 200
    status, hdrs, body = _req(port, "POST", "/v1/messages", headers={"Authorization": f"Bearer {rpm_lease.token}"}, body=b"{}")
    assert status == 429
    assert hdrs.get("Retry-After") == "5"
    assert json.loads(body)["error"] == "cabin_rpm_exceeded"

    # Instant revocation -> 401 on the very next request.
    assert server.runtime.store.revoke(cabin_id="cabin-conc") == 1
    status, _hdrs, _body = _req(port, "POST", "/v1/messages", headers={"Authorization": f"Bearer {conc_lease.token}"}, body=b"{}")
    assert status == 401


def test_accept_encoding_not_forwarded_and_secret_scrubbed(broker_env):
    server, handler, _tmp_path = broker_env
    tok = server.runtime.store.issue("cabin-1", ttl_seconds=600).token
    status, hdrs, body = _req(
        server.loopback_port,
        "POST",
        "/v1/messages",
        headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "gzip, br", "X-Test-Gzip-Echo": "1"},
        body=b"{}",
    )
    assert status == 401
    assert handler.received[-1]["headers"]["accept-encoding"] == "identity"
    assert "Content-Encoding" not in hdrs
    assert b"real-claude-oauth-val" not in body
    assert b"<REDACTED_SECRET>" in body


def test_encoded_upstream_body_is_refused(broker_env):
    server, _handler, tmp_path = broker_env
    tok = server.runtime.store.issue("cabin-1", ttl_seconds=600).token
    status, hdrs, body = _req(
        server.loopback_port,
        "POST",
        "/v1/messages",
        headers={"Authorization": f"Bearer {tok}", "X-Test-Gzip-Echo": "1", "X-Test-Force-Gzip": "1"},
        body=b"{}",
    )
    assert status == 502
    assert json.loads(body) == {"error": "upstream_encoded_body"}
    assert "Content-Encoding" not in hdrs
    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines() if line.strip()]
    assert audit[-1]["error"] == "upstream_encoded_body"
    assert audit[-1]["status"] == 502


def test_revoke_terminates_inflight_stream(broker_env):
    _assert_stream_interrupted(broker_env, stream="slow", ttl=600, revoke=True)


def test_expiry_terminates_idle_stream(broker_env):
    _assert_stream_interrupted(broker_env, stream="idle", ttl=1, revoke=False)


def _assert_stream_interrupted(broker_env, *, stream, ttl, revoke):
    server, _, tmp_path = broker_env
    issued = server.runtime.store.issue("worker-01", ttl_seconds=ttl)
    conn = http.client.HTTPConnection("127.0.0.1", server.loopback_port, timeout=5)
    try:
        headers = {"Authorization": f"Bearer {issued.token}", "X-Test-Stream": stream}
        conn.request("POST", "/v1/messages", body=b"{}", headers=headers)
        with conn.getresponse() as resp:
            assert resp.status == 200
            assert resp.read1(8192).startswith(b"data: ")
            started = time.monotonic()
            if revoke:
                assert LeaseStore(server.config.db_path).revoke(cabin_id="worker-01") == 1
            with pytest.raises(http.client.IncompleteRead):
                resp.read()
            assert time.monotonic() - started < 5
            if not revoke:
                assert time.time() >= issued.lease.expires_at
    finally:
        conn.close()

    assert server.runtime.total_inflight == 0
    record = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8"))
    assert record["error"] == "lease_revoked_midstream"


def _raw_post(port: int, target: str, headers: dict[str, str], body: bytes) -> bytes:
    lines = [f"POST {target} HTTP/1.1", "Host: 127.0.0.1", f"Content-Length: {len(body)}"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw)
        out = b""
        while True:
            try:
                data = sock.recv(65536)
            except ConnectionResetError:
                break
            if not data:
                break
            out += data
    return out


@pytest.mark.parametrize("variant", ["content-length", "chunked"])
def test_upstream_truncation_is_not_reported_as_complete(broker_env, variant):
    server, _handler, tmp_path = broker_env
    port = server.loopback_port
    tok = server.runtime.store.issue("cabin-trunc", ttl_seconds=600).token

    raw = _raw_post(
        port,
        "/v1/messages",
        {"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "X-Test-Truncate": variant},
        b'{"model":"claude-sonnet"}',
    )
    assert raw.startswith(b"HTTP/1.1 200")
    # No complete-looking body and no second response injected into the open stream.
    assert not raw.endswith(b"0\r\n\r\n")
    assert b"HTTP/1.1 502" not in raw[len(b"HTTP/1.1 200"):]

    deadline = time.monotonic() + 5
    rec = None
    while time.monotonic() < deadline:
        audit = tmp_path / "audit.jsonl"
        records = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()] if audit.exists() else []
        mine = [r for r in records if r.get("cabin_id") == "cabin-trunc"]
        if mine:
            rec = mine[-1]
            break
        time.sleep(0.05)
    assert rec is not None
    assert rec["status"] == 502
    assert rec.get("error") not in (None, "client_disconnected")
    if variant == "content-length":
        assert rec["error"] == "upstream_truncated"
