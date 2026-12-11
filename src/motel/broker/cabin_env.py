"""Cabin environment helpers, log scrubbers and SSH forced-command dispatcher for ``motel broker``.

Encodes lessons from multi-agent cabin runs:
- Nested JSON env templates use ``<USE_TOP_LEVEL_TOKEN>`` so shallow redactors never leak the raw token.
- Generated Codex ``config.toml`` sets ``[shell_environment_policy]`` to exclude broker token variables from
  child test subprocesses so failing tests cannot print lease tokens in ``os.environ`` dumps.
- ``scrub_lease_tokens`` strips ``oa_cred_*`` tokens from collected worker logs.
- ``parse_mint_dispatch_command`` enforces a strict command allowlist for least-privilege SSH minting keys.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any

from motel.errors import Refused, Usage

TOKEN_PLACEHOLDER = "<USE_TOP_LEVEL_TOKEN>"
LEASE_TOKEN_RE = re.compile(r"oa_cred_[A-Za-z0-9_-]+")
SECRET_REPLACEMENT = b"<REDACTED_SECRET>"

# Subcommands a least-privilege minting host may run over forced-command SSH.
MINT_DISPATCH_SUBCOMMANDS = frozenset({"issue", "revoke", "list", "status", "ca"})
# Flags forbidden over forced-command SSH (prevents redirecting DB/CA paths or revoking another host's leases).
MINT_DISPATCH_FORBIDDEN_FLAGS = frozenset({"--db", "--ca", "--pool-file", "--audit", "--tls-cert", "--tls-key"})
SHELL_META_RE = re.compile(r"[;&|`$<>()\n\r]")


def scrub_lease_tokens(text: str, replacement: str = "<REDACTED_LEASE_TOKEN>") -> str:
    """Replace any ``oa_cred_*`` synthetic lease token in ``text``."""
    return LEASE_TOKEN_RE.sub(replacement, text)


def _secret_variants(secrets_to_scrub: tuple[str, ...]) -> list[bytes]:
    variants: list[bytes] = []
    for raw in secrets_to_scrub:
        if not raw:
            continue
        raw_b = raw.encode("utf-8", errors="ignore")
        if raw_b and raw_b not in variants:
            variants.append(raw_b)
        json_escaped = json.dumps(raw)[1:-1].encode("utf-8", errors="ignore")
        if json_escaped and json_escaped not in variants:
            variants.append(json_escaped)
    # Longest first so prefix secrets do not shadow longer forms.
    variants.sort(key=len, reverse=True)
    return variants


def scrub_secrets(data: bytes, secrets_to_scrub: tuple[str, ...]) -> bytes:
    """Scrub exact raw and JSON-escaped secret byte sequences from ``data``."""
    if not data or not secrets_to_scrub:
        return data
    out = data
    for needle in _secret_variants(secrets_to_scrub):
        if needle in out:
            out = out.replace(needle, SECRET_REPLACEMENT)
    return out


class StreamSecretScrubber:
    """Streaming chunk scrubber that also catches secrets split across chunk boundaries."""

    def __init__(self, secrets_to_scrub: tuple[str, ...]) -> None:
        self._variants = _secret_variants(secrets_to_scrub)
        self._max_len = max((len(v) for v in self._variants), default=0)
        self._tail = b""

    def feed(self, chunk: bytes) -> bytes:
        if not chunk or not self._variants:
            return chunk
        buf = self._tail + chunk
        for needle in self._variants:
            if needle in buf:
                buf = buf.replace(needle, SECRET_REPLACEMENT)
        keep = self._max_len - 1
        if keep > 0 and len(buf) > keep:
            emit, self._tail = buf[:-keep], buf[-keep:]
            return emit
        if keep > 0:
            self._tail = buf
            return b""
        return buf

    def flush(self) -> bytes:
        if not self._tail:
            return b""
        out = self._tail
        self._tail = b""
        for needle in self._variants:
            if needle in out:
                out = out.replace(needle, SECRET_REPLACEMENT)
        return out


def render_codex_config(
    base_url: str,
    *,
    model: str = "gpt-5.4",
    provider_name: str = "broker",
) -> str:
    """Render a zero-secret Codex ``config.toml`` targeting the broker.

    Includes ``[shell_environment_policy]`` to keep broker lease tokens out of child test subprocesses.
    """
    clean_url = base_url.rstrip("/")
    return (
        f'model_provider = "{provider_name}"\n'
        f'model = "{model}"\n\n'
        "[shell_environment_policy]\n"
        'exclude = ["BROKER_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY"]\n\n'
        f"[model_providers.{provider_name}]\n"
        'name = "Motel Broker"\n'
        f'base_url = "{clean_url}/backend-api/codex"\n'
        'env_key = "BROKER_TOKEN"\n'
        'wire_api = "responses"\n'
    )


def render_cabin_env(
    base_url: str,
    *,
    ca_path: str = "/etc/motel-broker/ca.pem",
    model: str = "gpt-5.4",
) -> dict[str, Any]:
    """Render placeholder-only cabin environment templates and Codex config.

    Never embeds a raw lease token in nested dicts so shallow log redactors cannot leak it.
    """
    clean_url = base_url.rstrip("/")
    return {
        "broker_https_url": clean_url,
        "claude_env": {
            "ANTHROPIC_BASE_URL": clean_url,
            "CLAUDE_CODE_OAUTH_TOKEN": TOKEN_PLACEHOLDER,
            "NODE_EXTRA_CA_CERTS": ca_path,
        },
        "codex_env": {
            "BROKER_TOKEN": TOKEN_PLACEHOLDER,
            "CODEX_CA_CERTIFICATE": ca_path,
        },
        "gemini_env": {
            "GOOGLE_GEMINI_BASE_URL": clean_url,
            "GEMINI_API_KEY": TOKEN_PLACEHOLDER,
        },
        "codex_config_toml": render_codex_config(clean_url, model=model),
    }


def parse_mint_dispatch_command(orig_cmd: str) -> list[str]:
    """Validate and parse an ``SSH_ORIGINAL_COMMAND`` for least-privilege lease minting.

    Allows only ``issue``, ``revoke`` (single cabin only, never ``--all``), ``list``, ``status`` and ``ca``.
    Rejects shell metacharacters and state-path override flags.
    """
    raw = (orig_cmd or "").strip()
    if not raw:
        raise Usage("empty forced-command request", "motel broker mint-dispatch --help")
    if SHELL_META_RE.search(raw):
        raise Refused("shell metacharacters are not allowed in mint-dispatch commands", "motel broker --help")
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise Usage(f"malformed command quoting: {exc}", "motel broker mint-dispatch --help") from None
    if not tokens:
        raise Usage("empty forced-command request", "motel broker mint-dispatch --help")

    sub = tokens[0]
    if sub not in MINT_DISPATCH_SUBCOMMANDS:
        allowed = ", ".join(sorted(MINT_DISPATCH_SUBCOMMANDS))
        raise Refused(f"mint-dispatch does not allow subcommand {sub!r} (allowed: {allowed})", "motel broker --help")

    rest = tokens[1:]
    for arg in rest:
        flag = arg.split("=", 1)[0]
        if flag in MINT_DISPATCH_FORBIDDEN_FLAGS:
            raise Refused(f"mint-dispatch forbids option {flag}", "motel broker --help")
        if sub == "revoke" and flag == "--all":
            raise Refused("mint-dispatch forbids revoking all leases; pass --cabin ID", "motel broker revoke --help")

    return [sub, *rest]
