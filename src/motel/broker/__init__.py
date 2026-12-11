"""Swap-on-access LLM credential broker for disposable cabins.

A zero-dependency (Python 3.11+ standard library only) streaming reverse proxy that keeps real provider
OAuth tokens and API keys off disposable cabins:

- Cabins hold only a short-lived synthetic ``oa_cred_*`` lease token (optionally source-IP locked).
- Leases are stored as SHA-256 hashes in SQLite WAL with TTL, instant revocation, concurrency and RPM caps.
- Upstream credentials live in a hot-reloaded ``pool.json`` supporting priority tiers (e.g. OAuth tier
  overflowing cleanly to API-key tier) across Anthropic, Codex OAuth, OpenAI API and Gemini API.
"""

from __future__ import annotations

from motel.broker.cabin_env import (
    LEASE_TOKEN_RE,
    TOKEN_PLACEHOLDER,
    parse_mint_dispatch_command,
    render_cabin_env,
    render_codex_config,
    scrub_lease_tokens,
    scrub_secrets,
)
from motel.broker.pool import AccountPool, AccountSlot
from motel.broker.proxy import BrokerConfig, BrokerServer, is_clean_path, match_provider
from motel.broker.store import TOKEN_PREFIX, IssuedLease, Lease, LeaseStore, hash_token, parse_ttl

__all__ = [
    "AccountPool",
    "AccountSlot",
    "BrokerConfig",
    "BrokerServer",
    "IssuedLease",
    "LEASE_TOKEN_RE",
    "Lease",
    "LeaseStore",
    "TOKEN_PLACEHOLDER",
    "TOKEN_PREFIX",
    "hash_token",
    "is_clean_path",
    "match_provider",
    "parse_mint_dispatch_command",
    "parse_ttl",
    "render_cabin_env",
    "render_codex_config",
    "scrub_lease_tokens",
    "scrub_secrets",
]
