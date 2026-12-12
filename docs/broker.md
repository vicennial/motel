# The credential broker (`motel broker`)

`motel broker` is a standalone, zero-dependency (Python 3.11+ standard library only) **swap-on-access HTTPS credential broker** for running large swarms of coding agents on disposable [cabins](cabins.md) without ever placing real provider OAuth tokens or API keys on a cabin.

```
controller host(s) ──ssh ForceCommand──> broker VM (TLS :443, SQLite WAL + pool.json)
                                               ▲                    │
                                      synthetic oa_cred_*           │ real OAuth / API key
                                      (IP-locked, TTL, RPM)         ▼
cabin(s) running claude / codex / gemini ──────┘      Anthropic / Codex / OpenAI / Gemini
  (zero real credentials on disk)
```

## Broker vs Concierge

motel includes two credential proxies for two different shapes of work:

| | `motel.concierge` ([docs/concierge.md](concierge.md)) | `motel broker` (this page) |
|---|---|---|
| **Primary use** | Single-controller `motel tour` jobs | Standalone broker VM shared by many cabins and controller hosts (40–80+ concurrent agents) |
| **Transport** | Per-attempt loopback listener over `ssh -R` | Direct TLS on `:443` (passes strict cabin egress firewalls that only permit `80`/`443`/DNS) |
| **Upstream pool** | One API key per binding, with per-attempt USD spend metering | Multi-account priority pool (`pool.json`, hot-reloaded): OAuth accounts (`priority: 10`) overflowing cleanly to API keys (`priority: 50`) |
| **Lease controls** | Per-attempt budget, body inspection, FDSTORE | SHA-256 SQLite WAL leases, TTL, instant revocation, optional source-IP lock, per-cabin concurrency and 60s RPM limits |

Use `concierge` when you want per-attempt USD spend caps inside `motel tour`. Use `broker` when you run multiple parallel agents per cabin or across multiple controller hosts and need pooled OAuth + API-key failover over standard HTTPS `:443`.

## Threat model

**Trusted:** the broker host, its `pool.json` / account files (`0640`), and the upstream LLM providers.  
**Untrusted:** the cabins (agents and tests running on them).

- **Real secrets never leave the broker.** Cabins receive only a short-lived `oa_cred_*` lease token. Only the token's SHA-256 hash is stored in SQLite WAL (`leases.db`), verified with `hmac.compare_digest`.
- **Strict route allowlist and path hygiene.** Requests outside the exact provider allowlist (`POST /v1/messages`, `POST /v1/messages/count_tokens`, `POST /backend-api/codex/responses`, `GET /backend-api/codex/models`, `POST /v1/responses`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /v1beta/models`, `POST /v1beta/models/<model>:<action>`), `CONNECT`, absolute-URI targets, `..`, `//`, control bytes, or encoded slash/dot escapes are refused with `403` before touching auth or upstream.
- **No redirects, no header smuggling.** Upstream connections never follow 3xx redirects. Client `Authorization`, `x-api-key`, `x-goog-api-key`, `chatgpt-account-id`, `Cookie`, `X-Forwarded-*`, `Forwarded`, `Via`, and hop-by-hop headers are stripped before injecting real upstream auth. For Gemini, any client `?key=` query parameter is stripped before forwarding.
- **Streaming secret scrubbing.** Upstream response headers and streamed chunks are scrubbed for exact raw and JSON-escaped upstream secrets across chunk boundaries.
- **Metadata-only audit log.** `audit.jsonl` records timestamp, `cabin_id`, source IP, provider, account name, path, status and latency — never prompts, responses, or tokens.
- **Loopback-only health.** `GET /healthz` answers only `127.0.0.1` / `::1`; remote callers receive `403`.

## Upstream pool (`pool.json`)

The broker hot-reloads `pool.json` automatically whenever its mtime changes (no restart needed). Accounts are selected by ascending `priority` (lower runs first), then least inflight with round-robin tie-breaking inside each tier:

```json
{
  "accounts": [
    {
      "name": "claude-oauth-1",
      "provider": "anthropic",
      "kind": "anthropic_oauth",
      "priority": 10,
      "max_concurrent": 4,
      "token_file": "/etc/motel-broker/accounts/claude-oauth-1.token"
    },
    {
      "name": "anthropic-api-overflow",
      "provider": "anthropic",
      "kind": "anthropic_api_key",
      "priority": 50,
      "max_concurrent": 8,
      "token_file": "/etc/motel-broker/accounts/anthropic-api.key"
    },
    {
      "name": "codex-oauth-1",
      "provider": "codex_oauth",
      "kind": "codex_oauth",
      "priority": 10,
      "max_concurrent": 4,
      "cred_file": "/etc/motel-broker/accounts/codex-1.json"
    },
    {
      "name": "openai-api-1",
      "provider": "openai_api",
      "kind": "openai_api_key",
      "priority": 50,
      "max_concurrent": 8,
      "token_file": "/etc/motel-broker/accounts/openai-api.key"
    },
    {
      "name": "gemini-api-1",
      "provider": "gemini_api",
      "kind": "gemini_api_key",
      "priority": 10,
      "max_concurrent": 8,
      "token_file": "/etc/motel-broker/accounts/gemini-api.key"
    }
  ]
}
```

Supported `kind` values:

| `kind` | Credential file format | Injected upstream header(s) |
|---|---|---|
| `anthropic_oauth` | Plain token file (`token_file`) or JSON with `claudeAiOauth.accessToken` (`cred_file`) | `Authorization: Bearer <token>` |
| `anthropic_api_key` | Plain API key file | `x-api-key: <key>` |
| `codex_oauth` | JSON with `tokens.access_token` and optional `tokens.account_id` | `Authorization: Bearer <access_token>`, `chatgpt-account-id: <account_id>` |
| `openai_api_key` | Plain API key file | `Authorization: Bearer <key>` |
| `gemini_api_key` | Plain API key file | `x-goog-api-key: <key>` |

## Running the broker on TLS `:443`

Strict motel cabin egress firewalls only permit outbound DNS, `80/tcp`, and `443/tcp`. Bind the broker on `:443` (with an optional `:8443` alias and loopback `:8444` for local `status` checks) as a dedicated non-root user with `CAP_NET_BIND_SERVICE`:

```ini
[Unit]
Description=Motel Swap-on-Access Credential Broker
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=motel-broker
Group=motel-broker
UMask=0007
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/motel-broker
ExecStart=/usr/local/bin/motel broker serve --https-port 443 --https-alt-port 8443 --loopback-port 8444
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
```

Place `/etc/motel-broker/accounts/` at `root:motel-broker 0750` (files `0640`) so secondary lease-minting users cannot read provider secrets.

## Least-privilege remote minting (`mint-dispatch`)

Multiple controller hosts can share one broker VM without SSH access to `/etc/motel-broker/accounts/`. Create a dedicated `broker-mint` user in a `broker-lease` group that has write access only to `/var/lib/motel-broker/` (and zero permission on `/etc/motel-broker/accounts/`), then pin the SSH key in `authorized_keys`:

```
restrict,command="/usr/local/bin/motel broker mint-dispatch --public-host broker.example.com" ssh-ed25519 AAAA... controller@example
```

`motel broker mint-dispatch` validates `SSH_ORIGINAL_COMMAND` and allows **only** `issue`, `revoke --cabin <id>`, `list`, `status`, and `ca`. It refuses `revoke --all`, shell metacharacters, and any `--db`/`--ca`/`--pool-file` override flags.

## Minting leases and configuring cabins

```bash
# Mint an IP-locked lease; --token-only prints only the raw token for safe shell capture
TOKEN=$(motel broker issue --cabin worker-01 --ttl 4h --ip 203.0.113.10 \
  --max-concurrency 20 --rpm 200 --public-host broker.example.com --token-only)

# Or emit JSON: the raw token appears ONLY at top-level .token; nested env maps use <USE_TOP_LEVEL_TOKEN>
motel broker issue --cabin worker-01 --ttl 4h --ip 203.0.113.10 --public-host broker.example.com --json

# Inspect active leases and live pool readiness
motel broker list --json
motel broker status --json

# Revoke before checking out a cabin
motel broker revoke --cabin worker-01
```

Revocation blocks new requests immediately. The broker checks in-flight requests for
revocation every two seconds and stops streams on lease expiry. Interrupted streams
end without a final chunk and log `lease_revoked_midstream`.

On the cabin, install the broker CA (`/etc/motel-broker/ca.pem`) and configure the agent CLIs with zero credential files on disk:

```bash
# Claude CLI (no ~/.claude/.credentials.json)
export ANTHROPIC_BASE_URL="https://broker.example.com"
export CLAUDE_CODE_OAUTH_TOKEN="$TOKEN"
export NODE_EXTRA_CA_CERTS="/etc/motel-broker/ca.pem"
claude -p "Run pytest and fix failures" < /dev/null

# Codex CLI (no ~/.codex/auth.json; write config.toml from `motel broker env`)
export BROKER_TOKEN="$TOKEN"
export CODEX_CA_CERTIFICATE="/etc/motel-broker/ca.pem"
codex exec "Run pytest and fix failures" < /dev/null

# Gemini API
export GOOGLE_GEMINI_BASE_URL="https://broker.example.com"
export GEMINI_API_KEY="$TOKEN"
```

## Cabin swarm hygiene (lessons from live runs)

1. **Always bind TLS `:443`** on the broker host so cabins behind strict egress firewalls (`80`/`443`/DNS only) reach the broker without weakening cabin firewall rules.
2. **Redirect `< /dev/null`** to headless `claude -p` and `codex exec` over SSH so neither CLI stalls waiting for stdin EOF.
3. **Do not store lease tokens in `/dev/shm` across SSH calls.** Ubuntu's `systemd-logind` (`RemoveIPC=yes`) deletes user-owned `/dev/shm/*` files on SSH disconnect. Write short-lived tokens `0600` inside an ephemeral workspace directory (and `export` in a subshell instead of passing via `env TOKEN=...` argv).
4. **Keep lease tokens out of child test subprocesses and scrub collected logs.** `motel broker env` / `issue` writes `[shell_environment_policy]` (`exclude = ["BROKER_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY"]`) into the generated Codex `config.toml` so failing test suites do not dump tokens from `os.environ`. Pipe collected worker logs through `motel broker scrub` as a second layer of defense.
5. **Use a private `TMPDIR` per worker** when running multiple agents on one cabin so concurrent test runs do not collide in `/tmp`.
6. **Size concurrency caps for multi-worker cabins.** Default `--max-concurrency 12 --rpm 60` fits ~4–8 workers per cabin; bump to `--max-concurrency 20 --rpm 200` when packing 12–16 concurrent workers onto a large cabin (`cpx52`/`cpx62`).
