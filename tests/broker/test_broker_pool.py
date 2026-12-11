"""Unit tests for ``motel.broker.pool`` (priority tiers, round-robin, overflow, hot-reload)."""

from __future__ import annotations

import json
import os

from motel.broker.pool import AccountPool


def _write_pool(path, accounts):
    path.write_text(json.dumps({"accounts": accounts}), encoding="utf-8")


def test_priority_overflow_and_round_robin(tmp_path):
    oauth1 = tmp_path / "claude-1.tok"
    oauth2 = tmp_path / "claude-2.tok"
    apikey = tmp_path / "anthropic.key"
    oauth1.write_text("oauth-secret-one\n", encoding="utf-8")
    oauth2.write_text(json.dumps({"claudeAiOauth": {"accessToken": "oauth-secret-two"}}), encoding="utf-8")
    apikey.write_text("api-overflow-key\n", encoding="utf-8")

    pool_file = tmp_path / "pool.json"
    _write_pool(
        pool_file,
        [
            {"name": "claude-1", "provider": "anthropic", "kind": "anthropic_oauth", "priority": 10, "max_concurrent": 1, "token_file": str(oauth1)},
            {"name": "claude-2", "provider": "anthropic", "kind": "anthropic_oauth", "priority": 10, "max_concurrent": 1, "cred_file": str(oauth2)},
            {"name": "api-fallback", "provider": "anthropic", "kind": "anthropic_api_key", "priority": 50, "max_concurrent": 1, "token_file": str(apikey)},
        ],
    )
    pool = AccountPool(pool_file)

    # First two acquisitions balance across the priority-10 OAuth tier.
    s1, h1 = pool.acquire("anthropic")
    s2, h2 = pool.acquire("anthropic")
    assert {s1.name, s2.name} == {"claude-1", "claude-2"}
    assert h1["authorization"].startswith("Bearer oauth-secret-")
    assert h2["authorization"].startswith("Bearer oauth-secret-")

    # Third acquisition spills over to priority-50 API key automatically.
    s3, h3 = pool.acquire("anthropic")
    assert s3.name == "api-fallback"
    assert h3 == {"x-api-key": "api-overflow-key"}

    # Fourth reports saturation.
    s4, err = pool.acquire("anthropic")
    assert s4 is None
    assert err == "upstream_pool_saturated"

    # Releasing an OAuth slot makes OAuth preferred again.
    pool.release(s1)
    s5, _h5 = pool.acquire("anthropic")
    assert s5.name == s1.name
    for slot in (s2, s3, s5):
        pool.release(slot)


def test_codex_openai_gemini_formats_and_hot_reload(tmp_path):
    codex_json = tmp_path / "codex.json"
    codex_json.write_text(
        json.dumps({"tokens": {"access_token": "codex-jwt-1", "account_id": "acct-99"}}),
        encoding="utf-8",
    )
    openai_key = tmp_path / "openai.key"
    openai_key.write_text("openai-key-1\n", encoding="utf-8")
    gemini_key = tmp_path / "gemini.key"
    gemini_key.write_text("gemini-key-1\n", encoding="utf-8")

    pool_file = tmp_path / "pool.json"
    _write_pool(
        pool_file,
        [
            {"name": "codex-1", "provider": "codex_oauth", "kind": "codex_oauth", "cred_file": str(codex_json)},
            {"name": "openai-1", "provider": "openai_api", "kind": "openai_api_key", "token_file": str(openai_key)},
            {"name": "gemini-1", "provider": "gemini_api", "kind": "gemini_api_key", "token_file": str(gemini_key)},
        ],
    )
    pool = AccountPool(pool_file)

    sc, hc = pool.acquire("codex_oauth")
    assert sc.name == "codex-1"
    assert hc == {"authorization": "Bearer codex-jwt-1", "chatgpt-account-id": "acct-99"}

    so, ho = pool.acquire("openai_api")
    assert ho == {"authorization": "Bearer openai-key-1"}

    sg, hg = pool.acquire("gemini_api")
    assert hg == {"x-goog-api-key": "gemini-key-1"}

    # Hot-reload preserves inflight count on unchanged slots and picks up newly added slots.
    st_before = pool_file.stat()
    _write_pool(
        pool_file,
        [
            {"name": "codex-1", "provider": "codex_oauth", "kind": "codex_oauth", "cred_file": str(codex_json)},
            {"name": "gemini-1", "provider": "gemini_api", "kind": "gemini_api_key", "token_file": str(gemini_key)},
        ],
    )
    os.utime(pool_file, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))

    summary = pool.summary()
    assert summary["codex_oauth"]["inflight"] == 1
    assert summary["codex_oauth"]["ready"] == 1
    assert "openai_api" not in summary

    pool.release(sc)
    pool.release(so)
    pool.release(sg)
    assert pool.summary()["codex_oauth"]["inflight"] == 0


def test_missing_credentials_and_unknown_provider(tmp_path):
    pool_file = tmp_path / "pool.json"
    _write_pool(
        pool_file,
        [{"name": "broken", "provider": "anthropic", "kind": "anthropic_api_key", "token_file": str(tmp_path / "nope.key")}],
    )
    pool = AccountPool(pool_file)
    slot, err = pool.acquire("anthropic")
    assert slot is None
    assert err == "upstream_credentials_missing"

    slot2, err2 = pool.acquire("gemini_api")
    assert slot2 is None
    assert err2 == "no_upstream_accounts_configured"
