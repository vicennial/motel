"""Unit tests for ``motel.broker.store`` (SQLite WAL lease lifecycle and validation)."""

from __future__ import annotations

import sqlite3

import pytest

from motel.broker.store import TOKEN_PREFIX, LeaseStore, hash_token, parse_ttl
from motel.errors import Usage


def test_parse_ttl_valid_and_invalid():
    assert parse_ttl("30s") == 30.0
    assert parse_ttl("15m") == 900.0
    assert parse_ttl("4h") == 14400.0
    assert parse_ttl("2d") == 172800.0
    for bad in ("", "0h", "-5m", "10x", "4 hours", "abc"):
        with pytest.raises(Usage):
            parse_ttl(bad)


def test_issue_lookup_hash_only_and_touch(tmp_path):
    db = tmp_path / "leases.db"
    store = LeaseStore(db)
    issued = store.issue(
        "worker-01",
        ttl_seconds=3600,
        pool="anthropic,codex_oauth",
        allowed_ip="203.0.113.10",
        max_concurrency=16,
        rpm=120,
        note="batch-1",
        now=1_700_000_000.0,
    )
    assert issued.token.startswith(TOKEN_PREFIX)
    assert issued.lease.cabin_id == "worker-01"
    assert issued.lease.allows_provider("anthropic")
    assert issued.lease.allows_provider("codex_oauth")
    assert not issued.lease.allows_provider("gemini_api")

    # Verify raw token is NEVER persisted in SQLite.
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT token_hash, token_prefix FROM leases").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == hash_token(issued.token)
    assert issued.token not in rows[0][0]
    assert issued.token != rows[0][1]

    # Lookup succeeds before expiry and fails at/after expiry.
    found = store.lookup(issued.token, now=1_700_000_100.0)
    assert found is not None
    assert found.id == issued.lease.id
    assert store.is_active(found.id, now=found.expires_at - 1)
    assert not store.is_active(found.id, now=found.expires_at)
    assert not store.is_active(found.id + 1, now=found.expires_at - 1)
    assert found.allowed_ip == "203.0.113.10"
    assert store.lookup(issued.token, now=1_700_003_600.0) is None
    assert store.lookup("not-a-valid-prefix", now=1_700_000_100.0) is None
    assert store.lookup(f"{TOKEN_PREFIX}wrong", now=1_700_000_100.0) is None

    # Touch updates request count and last_used_at.
    store.touch(found.id, now=1_700_000_200.0)
    listed = store.list_leases(now=1_700_000_300.0)
    assert len(listed) == 1
    assert listed[0]["requests"] == 1
    assert listed[0]["status"] == "active"


def test_revoke_single_and_all(tmp_path):
    store = LeaseStore(tmp_path / "leases.db")
    l1 = store.issue("cabin-a", ttl_seconds=600, now=1000.0)
    l2 = store.issue("cabin-b", ttl_seconds=600, now=1000.0)
    l3 = store.issue("cabin-c", ttl_seconds=600, now=1000.0)
    assert store.active_count(now=1005.0) == 3

    revoked_a = store.revoke(cabin_id="cabin-a", now=1010.0)
    assert revoked_a == 1
    assert not store.is_active(l1.lease.id, now=1011.0)
    assert store.lookup(l1.token, now=1011.0) is None
    assert store.lookup(l2.token, now=1011.0) is not None
    assert store.active_count(now=1011.0) == 2

    revoked_rest = store.revoke(revoke_all=True, now=1020.0)
    assert revoked_rest == 2
    assert store.lookup(l2.token, now=1021.0) is None
    assert store.lookup(l3.token, now=1021.0) is None
    assert store.active_count(now=1021.0) == 0

    active_only = store.list_leases(include_inactive=False, now=1021.0)
    assert active_only == []
    all_rows = store.list_leases(include_inactive=True, now=1021.0)
    assert len(all_rows) == 3
    assert all(r["status"] == "revoked" for r in all_rows)


def test_issue_validation_rejects_bad_inputs(tmp_path):
    store = LeaseStore(tmp_path / "leases.db")
    with pytest.raises(Usage):
        store.issue("../evil")
    with pytest.raises(Usage):
        store.issue("cabin-1", pool="unknown_provider")
    with pytest.raises(Usage):
        store.issue("cabin-1", allowed_ip="not-an-ip")
    with pytest.raises(Usage):
        store.issue("cabin-1", max_concurrency=0)
    with pytest.raises(Usage):
        store.issue("cabin-1", rpm=0)
