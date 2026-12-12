"""SQLite WAL lease store for ``motel broker``.

Raw lease tokens (``oa_cred_*``) are returned once at issue time and never stored; only their SHA-256
digest and a short display prefix are persisted. Verification uses ``hmac.compare_digest``.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from motel.errors import Usage

TOKEN_PREFIX = "oa_cred_"
CABIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
TTL_RE = re.compile(r"^(\d+)([smhd])$")
ALLOWED_POOLS = frozenset({"anthropic", "codex_oauth", "openai_api", "gemini_api"})


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest of a lease token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_ttl(spec: str) -> float:
    """Parse a positive duration such as ``30m``, ``4h``, ``1d`` into seconds."""
    text = (spec or "").strip().lower()
    match = TTL_RE.fullmatch(text)
    if not match:
        raise Usage(f"invalid --ttl {spec!r} (expected e.g. 30m, 4h, 1d)", "motel broker issue --help")
    val, unit = int(match.group(1)), match.group(2)
    if val <= 0:
        raise Usage("--ttl must be greater than zero", "motel broker issue --help")
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return float(val * mult)


def validate_cabin_id(cabin_id: str) -> str:
    """Validate a cabin identifier for lease records."""
    cleaned = (cabin_id or "").strip()
    if not CABIN_ID_RE.fullmatch(cleaned):
        raise Usage(
            f"invalid --cabin {cabin_id!r} (use 1-80 letters, digits, '.', '_' or '-')",
            "motel broker issue --help",
        )
    return cleaned


def validate_pool(pool: str) -> str:
    """Validate ``all``, ``*``, or a comma-separated list of known provider pool names."""
    cleaned = (pool or "").strip()
    if cleaned in ("all", "*"):
        return "all"
    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if not parts:
        raise Usage("empty --pool specification", "motel broker issue --help")
    unknown = [p for p in parts if p not in ALLOWED_POOLS]
    if unknown:
        allowed = ", ".join(sorted(ALLOWED_POOLS))
        raise Usage(f"unknown provider(s) in --pool: {', '.join(unknown)} (allowed: all, {allowed})", "motel broker issue --help")
    return ",".join(dict.fromkeys(parts))


def validate_ip(ip_str: str | None) -> str | None:
    """Validate an optional IPv4/IPv6 source-IP lock."""
    if ip_str is None:
        return None
    cleaned = ip_str.strip()
    if not cleaned:
        return None
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        raise Usage(f"invalid --ip {ip_str!r} (expected an IPv4 or IPv6 address)", "motel broker issue --help") from None


def fmt_utc(ts: float | None) -> str:
    """Format a POSIX timestamp as ISO-8601 UTC, or ``-`` if unset."""
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Lease:
    """An active, validated cabin lease."""

    id: int
    cabin_id: str
    pool: str
    allowed_ip: str | None
    max_concurrency: int
    rpm: int
    expires_at: float

    def allows_provider(self, provider: str) -> bool:
        if self.pool in ("all", "*"):
            return True
        allowed = {p.strip() for p in self.pool.split(",") if p.strip()}
        return provider in allowed


@dataclass(frozen=True)
class IssuedLease:
    """Result of issuing a new lease; ``token`` is returned once and never stored."""

    lease: Lease
    token: str
    token_prefix: str
    created_at: float


class LeaseStore:
    """SQLite WAL backing store for synthetic cabin leases."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path, timeout=10) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cabin_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    token_prefix TEXT NOT NULL,
                    pool TEXT NOT NULL DEFAULT 'all',
                    allowed_ip TEXT,
                    max_concurrency INTEGER NOT NULL DEFAULT 12,
                    rpm INTEGER NOT NULL DEFAULT 60,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL,
                    last_used_at REAL,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    note TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leases_cabin ON leases(cabin_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_leases_hash ON leases(token_hash)")
            conn.commit()

    def issue(
        self,
        cabin_id: str,
        *,
        ttl_seconds: float = 14400.0,
        pool: str = "all",
        allowed_ip: str | None = None,
        max_concurrency: int = 12,
        rpm: int = 60,
        note: str | None = None,
        now: float | None = None,
    ) -> IssuedLease:
        cid = validate_cabin_id(cabin_id)
        pool_norm = validate_pool(pool)
        ip_norm = validate_ip(allowed_ip)
        if ttl_seconds <= 0:
            raise Usage("--ttl must be greater than zero", "motel broker issue --help")
        if max_concurrency < 1:
            raise Usage("--max-concurrency must be at least 1", "motel broker issue --help")
        if rpm < 1:
            raise Usage("--rpm must be at least 1", "motel broker issue --help")

        self.init()
        ts = time.time() if now is None else float(now)
        expires_at = ts + float(ttl_seconds)
        token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        token_hash = hash_token(token)
        token_prefix = token[:16]

        with sqlite3.connect(self.db_path, timeout=10) as conn:
            cur = conn.execute(
                """
                INSERT INTO leases (
                    cabin_id, token_hash, token_prefix, pool, allowed_ip,
                    max_concurrency, rpm, created_at, expires_at, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, token_hash, token_prefix, pool_norm, ip_norm, max_concurrency, rpm, ts, expires_at, note),
            )
            lease_id = int(cur.lastrowid or 0)
            conn.commit()

        lease = Lease(
            id=lease_id,
            cabin_id=cid,
            pool=pool_norm,
            allowed_ip=ip_norm,
            max_concurrency=max_concurrency,
            rpm=rpm,
            expires_at=expires_at,
        )
        return IssuedLease(lease=lease, token=token, token_prefix=token_prefix, created_at=ts)

    def lookup(self, raw_token: str, *, now: float | None = None) -> Lease | None:
        if not raw_token or not raw_token.startswith(TOKEN_PREFIX):
            return None
        if not self.db_path.is_file():
            return None
        digest = hash_token(raw_token)
        ts = time.time() if now is None else float(now)
        with sqlite3.connect(self.db_path, timeout=5) as conn:
            row = conn.execute(
                """
                SELECT id, cabin_id, pool, allowed_ip, max_concurrency, rpm, expires_at, revoked_at, token_hash
                FROM leases WHERE token_hash = ?
                """,
                (digest,),
            ).fetchone()
        if not row:
            return None
        if not hmac.compare_digest(str(row[8]), digest):
            return None
        if row[7] is not None or float(row[6]) <= ts:
            return None
        return Lease(
            id=int(row[0]),
            cabin_id=str(row[1]),
            pool=str(row[2]),
            allowed_ip=str(row[3]) if row[3] is not None else None,
            max_concurrency=int(row[4]),
            rpm=int(row[5]),
            expires_at=float(row[6]),
        )

    def is_active(self, lease_id: int, *, now: float | None = None) -> bool:
        """Fail closed if an in-flight lease can no longer be verified."""
        if not self.db_path.is_file():
            return False
        try:
            with closing(sqlite3.connect(self.db_path, timeout=2)) as conn:
                row = conn.execute(
                    "SELECT revoked_at, expires_at FROM leases WHERE id = ?", (lease_id,)
                ).fetchone()
        except sqlite3.Error:
            return False
        ts = time.time() if now is None else float(now)
        return row is not None and row[0] is None and float(row[1]) > ts

    def touch(self, lease_id: int, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        try:
            with sqlite3.connect(self.db_path, timeout=2) as conn:
                conn.execute(
                    "UPDATE leases SET last_used_at = ?, request_count = request_count + 1 WHERE id = ?",
                    (ts, lease_id),
                )
                conn.commit()
        except sqlite3.Error:
            pass

    def revoke(self, *, cabin_id: str | None = None, revoke_all: bool = False, now: float | None = None) -> int:
        if not revoke_all and not cabin_id:
            raise Usage("specify --cabin ID or --all", "motel broker revoke --help")
        self.init()
        ts = time.time() if now is None else float(now)
        with sqlite3.connect(self.db_path, timeout=10) as conn:
            if revoke_all:
                cur = conn.execute("UPDATE leases SET revoked_at = ? WHERE revoked_at IS NULL", (ts,))
            else:
                cid = validate_cabin_id(str(cabin_id))
                cur = conn.execute(
                    "UPDATE leases SET revoked_at = ? WHERE cabin_id = ? AND revoked_at IS NULL",
                    (ts, cid),
                )
            conn.commit()
            return int(cur.rowcount)

    def list_leases(self, *, include_inactive: bool = False, limit: int = 50, now: float | None = None) -> list[dict[str, Any]]:
        if limit < 1:
            raise Usage("--limit must be at least 1", "motel broker list --help")
        self.init()
        ts = time.time() if now is None else float(now)
        with sqlite3.connect(self.db_path, timeout=10) as conn:
            rows = conn.execute(
                """
                SELECT id, cabin_id, token_prefix, pool, allowed_ip, max_concurrency, rpm,
                       created_at, expires_at, revoked_at, last_used_at, request_count, note
                FROM leases ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            status = "revoked" if row[9] is not None else ("expired" if float(row[8]) <= ts else "active")
            if not include_inactive and status != "active":
                continue
            items.append(
                {
                    "id": int(row[0]),
                    "cabin_id": str(row[1]),
                    "prefix": str(row[2]),
                    "status": status,
                    "pool": str(row[3]),
                    "allowed_ip": row[4],
                    "max_concurrency": int(row[5]),
                    "rpm": int(row[6]),
                    "created_at": fmt_utc(row[7]),
                    "expires_at": fmt_utc(row[8]),
                    "requests": int(row[11]),
                    "last_used_at": fmt_utc(row[10]),
                    "note": row[12],
                }
            )
        return items

    def active_count(self, *, now: float | None = None) -> int:
        if not self.db_path.is_file():
            return 0
        ts = time.time() if now is None else float(now)
        with sqlite3.connect(self.db_path, timeout=5) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM leases WHERE revoked_at IS NULL AND expires_at > ?",
                (ts,),
            ).fetchone()
        return int(row[0]) if row else 0
