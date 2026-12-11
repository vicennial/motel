"""CLI, redaction, Codex env policy, and SSH mint-dispatch tests for ``motel broker``."""

from __future__ import annotations

import io
import json

import pytest

from motel import cli as top_cli
from motel.broker import cli as broker_cli
from motel.broker.cabin_env import TOKEN_PLACEHOLDER, parse_mint_dispatch_command, scrub_lease_tokens
from motel.errors import Refused, Usage


def _run_broker(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    code = broker_cli.main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_top_level_cli_routes_and_lists_broker():
    assert "broker" in top_cli.ROUTES
    listed = {name for _title, items in top_cli.HELP_GROUPS for name, _text in items}
    assert "broker" in listed


def test_issue_json_has_no_nested_token_and_includes_codex_shell_policy(tmp_path):
    db = tmp_path / "leases.db"
    code, out, err = _run_broker(
        "issue",
        "--cabin",
        "worker-01",
        "--ttl",
        "2h",
        "--ip",
        "203.0.113.10",
        "--public-host",
        "broker.example.com",
        "--db",
        str(db),
        "--json",
    )
    assert code == 0, err
    doc = json.loads(out)
    assert doc["ok"] is True
    assert doc["token"].startswith("oa_cred_")
    assert doc["broker_https_url"] == "https://broker.example.com"
    # Raw token must NEVER be duplicated inside nested env dicts.
    assert doc["claude_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN_PLACEHOLDER
    assert doc["codex_env"]["BROKER_TOKEN"] == TOKEN_PLACEHOLDER
    assert doc["gemini_env"]["GEMINI_API_KEY"] == TOKEN_PLACEHOLDER
    assert doc["token"] not in json.dumps(doc["claude_env"])
    assert doc["token"] not in json.dumps(doc["codex_env"])
    assert doc["token"] not in json.dumps(doc["gemini_env"])
    # Codex config protects child test processes from inheriting broker tokens.
    assert "[shell_environment_policy]" in doc["codex_config_toml"]
    assert 'exclude = ["BROKER_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY"]' in doc["codex_config_toml"]

    # --token-only prints just the single token line.
    code, out, err = _run_broker("issue", "--cabin", "worker-02", "--db", str(db), "--token-only")
    assert code == 0, err
    token_line = out.strip()
    assert token_line.startswith("oa_cred_")
    assert len(out.splitlines()) == 1

    # list & revoke round-trip.
    code, out, err = _run_broker("list", "--db", str(db), "--json")
    assert code == 0, err
    leases = json.loads(out)["leases"]
    assert {item["cabin_id"] for item in leases} == {"worker-01", "worker-02"}

    code, out, err = _run_broker("revoke", "--cabin", "worker-01", "--db", str(db), "--json")
    assert code == 0, err
    assert json.loads(out)["revoked"] == 1


def test_scrub_removes_lease_tokens_from_files(tmp_path):
    log_file = tmp_path / "worker.log"
    sample_tok = "oa_cred_AbCdEf0123456789_xyz-99"
    log_file.write_text(f"env dump: BROKER_TOKEN={sample_tok}\nsecond line ok\n", encoding="utf-8")

    code, out, err = _run_broker("scrub", str(log_file))
    assert code == 0, err
    assert sample_tok not in out
    assert "<REDACTED_LEASE_TOKEN>" in out
    assert "second line ok" in out
    assert scrub_lease_tokens(f"a {sample_tok} b") == "a <REDACTED_LEASE_TOKEN> b"


def test_mint_dispatch_allowlist_and_blocks(tmp_path):
    db = tmp_path / "leases.db"
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nTEST\n-----END CERTIFICATE-----\n", encoding="utf-8")

    # Allowed subcommands work with pinned DB/CA.
    code, out, err = _run_broker(
        "mint-dispatch",
        "--db",
        str(db),
        "--ca",
        str(ca),
        "--public-host",
        "broker.example.com",
        "--command",
        "issue --cabin remote-01 --ttl 1h --token-only",
    )
    assert code == 0, err
    assert out.strip().startswith("oa_cred_")

    code, out, err = _run_broker(
        "mint-dispatch",
        "--db",
        str(db),
        "--ca",
        str(ca),
        "--command",
        "ca",
    )
    assert code == 0, err
    assert "BEGIN CERTIFICATE" in out

    # Revoke single cabin works, revoke --all is refused (exit 3).
    code, out, err = _run_broker(
        "mint-dispatch",
        "--db",
        str(db),
        "--ca",
        str(ca),
        "--command",
        "revoke --cabin remote-01 --json",
    )
    assert code == 0, err
    assert json.loads(out)["revoked"] == 1

    code, _out, err = _run_broker(
        "mint-dispatch",
        "--db",
        str(db),
        "--ca",
        str(ca),
        "--command",
        "revoke --all",
    )
    assert code == 3
    assert err.startswith("motel: ")

    # Shell escapes, disallowed verbs, and DB path overrides are refused.
    for bad in (
        "serve --no-tls",
        "issue --cabin a; rm -rf /",
        "issue --cabin a --db /tmp/other.db",
        "ca --ca /etc/passwd",
        "revoke --all",
    ):
        with pytest.raises(Refused):
            parse_mint_dispatch_command(bad)

    with pytest.raises(Usage):
        parse_mint_dispatch_command("")


def test_bare_broker_exits_2_with_help():
    code, out, _err = _run_broker()
    assert code == 2
    assert "motel broker" in out
    assert "examples:" in out
