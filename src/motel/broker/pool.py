"""Hot-reloaded upstream credential pool for ``motel broker``.

Reads ``pool.json`` on mtime change and schedules requests across accounts by ascending ``priority``
(for example, OAuth accounts at priority 10 overflowing automatically to API keys at priority 50),
balancing least-inflight with round-robin tie-breaking inside each priority tier.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("motel.broker.pool")

VALID_KINDS = frozenset(
    {
        "anthropic_oauth",
        "anthropic_api_key",
        "codex_oauth",
        "openai_api_key",
        "gemini_api_key",
    }
)


@dataclass
class AccountSlot:
    """One upstream credential source in ``pool.json``."""

    name: str
    provider: str  # anthropic | codex_oauth | openai_api | gemini_api
    kind: str  # anthropic_oauth | anthropic_api_key | codex_oauth | openai_api_key | gemini_api_key
    priority: int = 10
    max_concurrent: int = 4
    cred_file: str | None = None
    token_file: str | None = None
    enabled: bool = True
    inflight: int = field(default=0, repr=False)

    def read_auth_headers(self) -> dict[str, str] | None:
        """Read upstream authentication headers directly from disk (no caching of secrets)."""
        try:
            if self.kind == "anthropic_oauth":
                token = self._read_anthropic_oauth_token()
                return {"authorization": f"Bearer {token}"} if token else None
            if self.kind == "anthropic_api_key":
                key = self._read_plain_token()
                return {"x-api-key": key} if key else None
            if self.kind == "codex_oauth":
                access, account_id = self._read_codex_oauth()
                if not access:
                    return None
                hdrs = {"authorization": f"Bearer {access}"}
                if account_id:
                    hdrs["chatgpt-account-id"] = account_id
                return hdrs
            if self.kind == "openai_api_key":
                key = self._read_plain_token()
                return {"authorization": f"Bearer {key}"} if key else None
            if self.kind == "gemini_api_key":
                key = self._read_plain_token()
                return {"x-goog-api-key": key} if key else None
        except Exception as exc:
            log.warning("Failed reading credentials for account=%s: %s", self.name, type(exc).__name__)
            return None
        return None

    @staticmethod
    def extract_secret_values(headers: dict[str, str]) -> tuple[str, ...]:
        """Return raw secret strings carried in ``headers`` for response/error redaction."""
        found: list[str] = []
        for k, v in headers.items():
            kl = k.lower()
            val = v.strip()
            if not val:
                continue
            if kl == "authorization":
                parts = val.split(None, 1)
                secret = parts[1].strip() if len(parts) == 2 else val
                if secret:
                    found.append(secret)
            elif kl in ("x-api-key", "x-goog-api-key"):
                found.append(val)
        return tuple(dict.fromkeys(found))

    def _read_plain_token(self) -> str:
        path_str = self.token_file or self.cred_file
        if not path_str:
            return ""
        p = Path(path_str)
        if not p.is_file():
            return ""
        return p.read_text(encoding="utf-8").strip()

    def _read_anthropic_oauth_token(self) -> str:
        if self.token_file:
            return self._read_plain_token()
        if not self.cred_file:
            return ""
        p = Path(self.cred_file)
        if not p.is_file():
            return ""
        raw = p.read_text(encoding="utf-8").strip()
        if not raw.startswith("{"):
            return raw
        data = json.loads(raw)
        if isinstance(data, dict):
            oauth = data.get("claudeAiOauth")
            if isinstance(oauth, dict) and oauth.get("accessToken"):
                return str(oauth["accessToken"]).strip()
            if data.get("accessToken"):
                return str(data["accessToken"]).strip()
        return ""

    def _read_codex_oauth(self) -> tuple[str, str]:
        if not self.cred_file:
            return "", ""
        p = Path(self.cred_file)
        if not p.is_file():
            return "", ""
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "", ""
        tokens = data.get("tokens")
        if isinstance(tokens, dict):
            return str(tokens.get("access_token") or "").strip(), str(tokens.get("account_id") or "").strip()
        return str(data.get("access_token") or "").strip(), str(data.get("account_id") or "").strip()


class AccountPool:
    """Thread-safe, mtime-reloading pool of upstream provider accounts."""

    def __init__(self, pool_path: Path | str) -> None:
        self.pool_path = Path(pool_path)
        self._mtime_ns: int = -1
        self._accounts: dict[str, AccountSlot] = {}
        self._lock = threading.Lock()
        self._rr_cursor: dict[str, int] = defaultdict(int)

    def _maybe_reload_locked(self) -> None:
        if not self.pool_path.is_file():
            self._accounts = {}
            self._mtime_ns = -1
            return
        st = self.pool_path.stat()
        if st.st_mtime_ns == self._mtime_ns:
            return
        raw = json.loads(self.pool_path.read_text(encoding="utf-8"))
        accounts_list = raw.get("accounts", []) if isinstance(raw, dict) else []
        new_accounts: dict[str, AccountSlot] = {}
        for item in accounts_list:
            name = str(item["name"])
            kind = str(item["kind"])
            if kind not in VALID_KINDS:
                log.warning("Skipping account %s with unknown kind %r", name, kind)
                continue
            existing = self._accounts.get(name)
            slot = AccountSlot(
                name=name,
                provider=str(item["provider"]),
                kind=kind,
                priority=int(item.get("priority", 10 if "oauth" in kind else 50)),
                max_concurrent=max(1, int(item.get("max_concurrent", 4))),
                cred_file=item.get("cred_file"),
                token_file=item.get("token_file"),
                enabled=bool(item.get("enabled", True)),
                inflight=existing.inflight if existing else 0,
            )
            new_accounts[name] = slot
        self._accounts = new_accounts
        self._mtime_ns = st.st_mtime_ns
        log.info("Reloaded broker pool config: %d accounts", len(self._accounts))

    def acquire(self, provider: str) -> tuple[AccountSlot, dict[str, str]] | tuple[None, str]:
        """Acquire the best available account slot and its fresh auth headers for ``provider``."""
        with self._lock:
            self._maybe_reload_locked()
            candidates = [a for a in self._accounts.values() if a.enabled and a.provider == provider]
            if not candidates:
                return None, "no_upstream_accounts_configured"

            priorities = sorted({c.priority for c in candidates})
            any_saturated = False
            for prio in priorities:
                tier = [c for c in candidates if c.priority == prio]
                cursor_key = f"{provider}:{prio}"
                start = self._rr_cursor[cursor_key] % len(tier)
                ordered = tier[start:] + tier[:start]
                ordered.sort(key=lambda c: c.inflight)
                for slot in ordered:
                    if slot.inflight >= slot.max_concurrent:
                        any_saturated = True
                        continue
                    headers = slot.read_auth_headers()
                    if headers:
                        slot.inflight += 1
                        self._rr_cursor[cursor_key] = (start + 1) % len(tier)
                        return slot, headers
            if any_saturated:
                return None, "upstream_pool_saturated"
            return None, "upstream_credentials_missing"

    def release(self, slot: AccountSlot) -> None:
        """Decrement inflight count when a proxied request finishes (safe across hot-reloads)."""
        with self._lock:
            current = self._accounts.get(slot.name)
            if current is not None:
                current.inflight = max(0, current.inflight - 1)
            if current is not slot:
                slot.inflight = max(0, slot.inflight - 1)

    def summary(self) -> dict[str, dict[str, int]]:
        """Return per-provider readiness counts without exposing any credential material."""
        with self._lock:
            self._maybe_reload_locked()
            by_provider: dict[str, dict[str, int]] = {}
            for a in self._accounts.values():
                if not a.enabled:
                    continue
                entry = by_provider.setdefault(a.provider, {"accounts": 0, "ready": 0, "inflight": 0})
                entry["accounts"] += 1
                entry["inflight"] += a.inflight
                if a.read_auth_headers() is not None:
                    entry["ready"] += 1
            return by_provider

    def describe_slots(self) -> list[dict[str, Any]]:
        """Return metadata about configured accounts (no credentials)."""
        with self._lock:
            self._maybe_reload_locked()
            return [
                {
                    "name": a.name,
                    "provider": a.provider,
                    "kind": a.kind,
                    "priority": a.priority,
                    "max_concurrent": a.max_concurrent,
                    "enabled": a.enabled,
                    "inflight": a.inflight,
                    "ready": a.enabled and a.read_auth_headers() is not None,
                }
                for a in self._accounts.values()
            ]
