"""CLI for ``motel broker``: standalone swap-on-access LLM credential broker for cabins."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from motel.broker.cabin_env import (
    parse_mint_dispatch_command,
    render_cabin_env,
    scrub_lease_tokens,
)
from motel.broker.proxy import BrokerConfig, BrokerServer
from motel.broker.store import LeaseStore, fmt_utc, parse_ttl
from motel.errors import MotelError, NotFound, SystemFault, Usage

DEFAULT_DB = "/var/lib/motel-broker/leases.db"
DEFAULT_POOL = "/etc/motel-broker/pool.json"
DEFAULT_AUDIT = "/var/lib/motel-broker/audit.jsonl"
DEFAULT_CA = "/etc/motel-broker/tls/ca.pem"
DEFAULT_TLS_CERT = "/etc/motel-broker/tls/server.crt"
DEFAULT_TLS_KEY = "/etc/motel-broker/tls/server.key"
DEFAULT_PUBLIC_HOST = "broker.example.com"


class _BrokerParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise Usage(message, "motel broker --help")

    def exit(self, status: int = 0, message: str | None = None) -> None:
        if status:
            raise Usage((message or "").strip(), "motel broker --help")
        raise SystemExit(status)


def _base_url(public_host: str, https_port: int) -> str:
    host = public_host.strip().rstrip("/")
    if host.startswith(("http://", "https://")):
        return host
    return f"https://{host}" if https_port == 443 else f"https://{host}:{https_port}"


def build_parser() -> argparse.ArgumentParser:
    env_db = os.environ.get("MOTEL_BROKER_DB", DEFAULT_DB)
    env_pool = os.environ.get("MOTEL_BROKER_POOL", DEFAULT_POOL)
    env_audit = os.environ.get("MOTEL_BROKER_AUDIT", DEFAULT_AUDIT)
    env_ca = os.environ.get("MOTEL_BROKER_CA", DEFAULT_CA)
    env_cert = os.environ.get("MOTEL_BROKER_TLS_CERT", DEFAULT_TLS_CERT)
    env_key = os.environ.get("MOTEL_BROKER_TLS_KEY", DEFAULT_TLS_KEY)
    env_host = os.environ.get("MOTEL_BROKER_PUBLIC_HOST", DEFAULT_PUBLIC_HOST)
    env_https_port = int(os.environ.get("MOTEL_BROKER_HTTPS_PORT", "443"))
    env_alt_port = int(os.environ.get("MOTEL_BROKER_HTTPS_ALT_PORT", "8443"))
    env_loopback_port = int(os.environ.get("MOTEL_BROKER_LOOPBACK_PORT", "8444"))

    parser = _BrokerParser(
        prog="motel broker",
        allow_abbrev=False,
        description=(
            "Standalone swap-on-access LLM credential broker for cabins. "
            "Cabins hold only short-lived synthetic oa_cred_* lease tokens; real provider OAuth tokens "
            "and API keys stay on the broker host."
        ),
        epilog=(
            "examples:\n"
            "  motel broker serve --https-port 443 --https-alt-port 8443\n"
            "  motel broker issue --cabin worker-01 --ttl 4h --ip 203.0.113.10 --token-only\n"
            "  motel broker revoke --cabin worker-01\n"
            "  motel broker list --json\n"
            "  motel broker scrub worker.log\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="verb", parser_class=_BrokerParser, metavar="VERB")

    # serve
    p_srv = sub.add_parser("serve", allow_abbrev=False, help="run the streaming swap-on-access HTTPS/loopback proxy")
    p_srv.add_argument("--db", default=env_db, help=f"SQLite WAL lease database (default: {env_db})")
    p_srv.add_argument("--pool-file", default=env_pool, help=f"upstream account pool JSON (default: {env_pool})")
    p_srv.add_argument("--audit", default=env_audit, help=f"metadata-only audit JSONL path (default: {env_audit})")
    p_srv.add_argument("--tls-cert", default=env_cert, help="TLS server certificate PEM")
    p_srv.add_argument("--tls-key", default=env_key, help="TLS server private key PEM")
    p_srv.add_argument("--https-host", default=os.environ.get("MOTEL_BROKER_HTTPS_HOST", "0.0.0.0"), help="HTTPS bind host")
    p_srv.add_argument("--https-port", type=int, default=env_https_port, help="primary HTTPS port (default: 443)")
    p_srv.add_argument("--https-alt-port", type=int, default=env_alt_port, help="secondary HTTPS alias port (0 to disable)")
    p_srv.add_argument("--loopback-port", type=int, default=env_loopback_port, help="127.0.0.1 HTTP health/test port (0 to disable)")
    p_srv.add_argument("--no-tls", action="store_true", help="disable HTTPS listeners (loopback HTTP only)")
    p_srv.add_argument("--no-loopback", action="store_true", help="disable 127.0.0.1 loopback HTTP listener")

    # issue
    p_iss = sub.add_parser("issue", allow_abbrev=False, help="mint a short-lived synthetic oa_cred_* lease for a cabin")
    p_iss.add_argument("--cabin", required=True, help="cabin id (e.g. worker-01)")
    p_iss.add_argument("--ttl", default="4h", help="lease lifetime (e.g. 30m, 4h, 1d; default: 4h)")
    p_iss.add_argument("--pool", default="all", help="all or comma-separated: anthropic,codex_oauth,openai_api,gemini_api")
    p_iss.add_argument("--ip", default=None, help="optional source IPv4/IPv6 lock for the cabin")
    p_iss.add_argument("--max-concurrency", type=int, default=12, help="max simultaneous inflight requests (default: 12)")
    p_iss.add_argument("--rpm", type=int, default=60, help="max requests per 60s sliding window (default: 60)")
    p_iss.add_argument("--note", default=None, help="optional operator note")
    p_iss.add_argument("--public-host", default=env_host, help="broker hostname or URL used in rendered cabin env")
    p_iss.add_argument("--https-port", type=int, default=env_https_port, help="broker HTTPS port for rendered cabin env")
    p_iss.add_argument("--ca-path", default="/etc/motel-broker/ca.pem", help="CA path inside the cabin")
    p_iss.add_argument("--model", default="gpt-5.4", help="default model name in rendered Codex config.toml")
    p_iss.add_argument("--db", default=env_db, help="SQLite lease database path")
    p_iss.add_argument("--json", action="store_true", help="machine-readable JSON (raw token only at top-level .token)")
    p_iss.add_argument("--token-only", action="store_true", help="print only the raw lease token (safe for shell capture)")

    # revoke
    p_rev = sub.add_parser("revoke", allow_abbrev=False, help="revoke active lease(s) immediately")
    grp = p_rev.add_mutually_exclusive_group(required=True)
    grp.add_argument("--cabin", help="revoke all active leases for this cabin id")
    grp.add_argument("--all", action="store_true", help="revoke every active lease in the store")
    p_rev.add_argument("--db", default=env_db, help="SQLite lease database path")
    p_rev.add_argument("--json", action="store_true", help="machine-readable JSON output")

    # list
    p_ls = sub.add_parser("list", allow_abbrev=False, help="list cabin leases (active by default)")
    p_ls.add_argument("--all", action="store_true", help="include expired and revoked leases")
    p_ls.add_argument("--limit", type=int, default=50, help="maximum rows to return (default: 50)")
    p_ls.add_argument("--db", default=env_db, help="SQLite lease database path")
    p_ls.add_argument("--json", action="store_true", help="machine-readable JSON output")

    # status
    p_st = sub.add_parser("status", allow_abbrev=False, help="query live broker health and pool readiness on loopback")
    p_st.add_argument("--loopback-port", type=int, default=env_loopback_port, help="loopback HTTP port (default: 8444)")
    p_st.add_argument("--json", action="store_true", help="machine-readable JSON output")

    # ca
    p_ca = sub.add_parser("ca", allow_abbrev=False, help="print the broker TLS CA certificate PEM")
    p_ca.add_argument("--ca", default=env_ca, help="path to CA certificate PEM")

    # env
    p_env = sub.add_parser("env", allow_abbrev=False, help="print placeholder cabin environment templates and Codex config.toml")
    p_env.add_argument("--base-url", default=None, help="explicit broker base URL (default: from --public-host / --https-port)")
    p_env.add_argument("--public-host", default=env_host, help="broker hostname or IP")
    p_env.add_argument("--https-port", type=int, default=env_https_port, help="broker HTTPS port (default: 443)")
    p_env.add_argument("--ca-path", default="/etc/motel-broker/ca.pem", help="CA path inside the cabin")
    p_env.add_argument("--model", default="gpt-5.4", help="default model name in Codex config.toml")
    p_env.add_argument("--json", action="store_true", help="machine-readable JSON output")

    # scrub
    p_sc = sub.add_parser("scrub", allow_abbrev=False, help="redact oa_cred_* lease tokens from log files or stdin")
    p_sc.add_argument("files", nargs="*", help="files to scrub (omit or pass '-' to read stdin)")

    # mint-dispatch
    p_md = sub.add_parser(
        "mint-dispatch",
        allow_abbrev=False,
        help="SSH ForceCommand allowlist dispatcher for least-privilege lease minting",
    )
    p_md.add_argument("--command", default=None, help="command string to dispatch (default: $SSH_ORIGINAL_COMMAND)")
    p_md.add_argument("--db", default=env_db, help="pinned SQLite lease database path")
    p_md.add_argument("--ca", default=env_ca, help="pinned CA certificate PEM path")
    p_md.add_argument("--public-host", default=env_host, help="pinned public broker hostname")
    p_md.add_argument("--https-port", type=int, default=env_https_port, help="pinned HTTPS port")
    p_md.add_argument("--loopback-port", type=int, default=env_loopback_port, help="pinned loopback HTTP port")

    return parser


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = BrokerConfig(
        db_path=Path(args.db),
        pool_path=Path(args.pool_file),
        audit_path=Path(args.audit),
        tls_cert=None if args.no_tls else Path(args.tls_cert),
        tls_key=None if args.no_tls else Path(args.tls_key),
        https_host=args.https_host,
        https_port=None if args.no_tls or args.https_port <= 0 else args.https_port,
        https_alt_port=None if args.no_tls or args.https_alt_port <= 0 else args.https_alt_port,
        loopback_port=None if args.no_loopback or args.loopback_port <= 0 else args.loopback_port,
    )
    try:
        server = BrokerServer(cfg)
        server.serve_forever()
    except OSError as exc:
        raise SystemFault(f"broker failed to bind listener: {exc}", "motel broker serve --help") from None
    except RuntimeError as exc:
        raise Usage(str(exc), "motel broker serve --help") from None
    return 0


def _cmd_issue(args: argparse.Namespace, out: Any) -> int:
    ttl_s = parse_ttl(args.ttl)
    store = LeaseStore(args.db)
    issued = store.issue(
        args.cabin,
        ttl_seconds=ttl_s,
        pool=args.pool,
        allowed_ip=args.ip,
        max_concurrency=args.max_concurrency,
        rpm=args.rpm,
        note=args.note,
    )
    if args.token_only:
        print(issued.token, file=out)
        return 0

    url = _base_url(args.public_host, args.https_port)
    env_tpl = render_cabin_env(url, ca_path=args.ca_path, model=args.model)
    payload: dict[str, Any] = {
        "schema": "motel/v1",
        "ok": True,
        "cabin_id": issued.lease.cabin_id,
        "token": issued.token,
        "pool": issued.lease.pool,
        "allowed_ip": issued.lease.allowed_ip,
        "max_concurrency": issued.lease.max_concurrency,
        "rpm": issued.lease.rpm,
        "expires_at": fmt_utc(issued.lease.expires_at),
        **env_tpl,
    }
    if args.json:
        print(json.dumps(payload, indent=2), file=out)
        return 0

    print(
        f"Issued lease for cabin={issued.lease.cabin_id} "
        f"(expires {payload['expires_at']}, concurrency={issued.lease.max_concurrency}, rpm={issued.lease.rpm})",
        file=out,
    )
    print(f"Token: {issued.token}", file=out)
    print("\n# Claude CLI (zero credentials file on cabin):", file=out)
    print(f"export ANTHROPIC_BASE_URL={url}", file=out)
    print(f"export CLAUDE_CODE_OAUTH_TOKEN={issued.token}", file=out)
    print(f"export NODE_EXTRA_CA_CERTS={args.ca_path}", file=out)
    print("\n# Codex CLI (zero auth.json on cabin):", file=out)
    print(f"export BROKER_TOKEN={issued.token}", file=out)
    print(f"export CODEX_CA_CERTIFICATE={args.ca_path}", file=out)
    print("# Put in $CODEX_HOME/config.toml:", file=out)
    print(env_tpl["codex_config_toml"].rstrip(), file=out)
    return 0


def _cmd_revoke(args: argparse.Namespace, out: Any) -> int:
    store = LeaseStore(args.db)
    count = store.revoke(cabin_id=args.cabin, revoke_all=args.all)
    target = "ALL" if args.all else args.cabin
    if args.json:
        print(json.dumps({"schema": "motel/v1", "ok": True, "revoked": count, "cabin": target}), file=out)
    else:
        print(f"revoked {count} lease(s) for {target}", file=out)
    return 0


def _cmd_list(args: argparse.Namespace, out: Any) -> int:
    store = LeaseStore(args.db)
    items = store.list_leases(include_inactive=args.all, limit=args.limit)
    if args.json:
        print(json.dumps({"schema": "motel/v1", "ok": True, "leases": items}, indent=2), file=out)
        return 0
    if not items:
        print("No leases found.", file=out)
        return 0
    for it in items:
        print(
            f"#{it['id']} cabin={it['cabin_id']} [{it['status']}] pool={it['pool']} "
            f"ip={it['allowed_ip'] or '*'} conc={it['max_concurrency']} rpm={it['rpm']} "
            f"reqs={it['requests']} exp={it['expires_at']}",
            file=out,
        )
    return 0


def _cmd_status(args: argparse.Namespace, out: Any) -> int:
    url = f"http://127.0.0.1:{args.loopback_port}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            doc = json.loads(raw)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SystemFault(f"broker loopback status unavailable at {url}: {exc}", "motel broker serve --help") from None
    if args.json:
        print(json.dumps({"schema": "motel/v1", **doc}, indent=2), file=out)
        return 0
    print(
        f"ok={doc.get('ok')} active_leases={doc.get('active_leases')} inflight={doc.get('inflight_requests')}",
        file=out,
    )
    for prov, stats in sorted((doc.get("pool") or {}).items()):
        print(
            f"  {prov}: ready={stats.get('ready', 0)}/{stats.get('accounts', 0)} inflight={stats.get('inflight', 0)}",
            file=out,
        )
    return 0


def _cmd_ca(args: argparse.Namespace, out: Any) -> int:
    path = Path(args.ca)
    if not path.is_file():
        raise NotFound(f"CA certificate not found at {path}", "motel broker ca --ca /path/to/ca.pem")
    out.write(path.read_text(encoding="utf-8"))
    return 0


def _cmd_env(args: argparse.Namespace, out: Any) -> int:
    url = args.base_url.rstrip("/") if args.base_url else _base_url(args.public_host, args.https_port)
    tpl = render_cabin_env(url, ca_path=args.ca_path, model=args.model)
    if args.json:
        print(json.dumps({"schema": "motel/v1", "ok": True, **tpl}, indent=2), file=out)
        return 0
    print(f"# Broker base URL: {url}", file=out)
    print(f"# Put in $CODEX_HOME/config.toml:\n{tpl['codex_config_toml'].rstrip()}", file=out)
    return 0


def _cmd_scrub(args: argparse.Namespace, out: Any) -> int:
    files = args.files or ["-"]
    for item in files:
        if item == "-":
            out.write(scrub_lease_tokens(sys.stdin.read()))
        else:
            p = Path(item)
            if not p.is_file():
                raise NotFound(f"file not found: {item}", "motel broker scrub --help")
            out.write(scrub_lease_tokens(p.read_text(encoding="utf-8", errors="replace")))
    return 0


def _cmd_mint_dispatch(args: argparse.Namespace, out: Any, err: Any) -> int:
    raw_cmd = args.command if args.command is not None else os.environ.get("SSH_ORIGINAL_COMMAND", "")
    parsed = parse_mint_dispatch_command(raw_cmd)
    sub = parsed[0]
    rest = parsed[1:]
    # Inject operator-pinned state/config flags that the remote caller cannot override.
    pinned: list[str] = []
    if sub in ("issue", "revoke", "list"):
        pinned += ["--db", args.db]
    if sub == "issue":
        pinned += ["--public-host", args.public_host, "--https-port", str(args.https_port)]
    elif sub == "status":
        pinned += ["--loopback-port", str(args.loopback_port)]
    elif sub == "ca":
        pinned += ["--ca", args.ca]
    return main([sub, *pinned, *rest], out=out, err=err)


def main(argv: list[str] | None = None, *, out: Any = None, err: Any = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv
    try:
        parser = build_parser()
        if not argv:
            out.write(parser.format_help())
            return Usage.code
        args = parser.parse_args(argv)
        if not args.verb:
            out.write(parser.format_help())
            return Usage.code
        if args.verb == "serve":
            return _cmd_serve(args)
        if args.verb == "issue":
            return _cmd_issue(args, out)
        if args.verb == "revoke":
            return _cmd_revoke(args, out)
        if args.verb == "list":
            return _cmd_list(args, out)
        if args.verb == "status":
            return _cmd_status(args, out)
        if args.verb == "ca":
            return _cmd_ca(args, out)
        if args.verb == "env":
            return _cmd_env(args, out)
        if args.verb == "scrub":
            return _cmd_scrub(args, out)
        if args.verb == "mint-dispatch":
            return _cmd_mint_dispatch(args, out, err)
        raise Usage(f"unknown broker verb {args.verb!r}", "motel broker --help")
    except SystemExit as exc:
        return int(exc.code or 0)
    except MotelError as exc:
        if want_json:
            print(json.dumps(exc.as_json()), file=out)
        else:
            print(exc.line(), file=err)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
