# Security Guide

This server is a **local-first** tool that can also be exposed on a LAN or a
private network. The guardrails below are built in; the operational checklist at
the end is what you must do outside the app.

## 1. The MCP listener

| Setting | Default | Notes |
| :-- | :-- | :-- |
| Bind host | `127.0.0.1` | Loopback binds are open (no token required). |
| Port | `8765` (`0` = ephemeral) | The actual URL is printed at startup and returned by the Admin API. |
| Path | `/mcp` | Health endpoint: `/health`. |
| Auth | none on loopback | **Non-loopback binds require a bearer token.** |

### Non-loopback binds

Binding to `0.0.0.0`, a LAN address or a VPN interface requires a bearer token:

```bash
subagent-mcp --daemon --host 0.0.0.0 --port 8765 \
  --token "$(subagent-mcp config token generate)"
```

If you omit `--token`, the daemon generates a 32-byte URL-safe token and prints
it **once** at startup. The GUI's Tab 1 has the same generator and a warning
when the bind is not loopback. A non-loopback bind without a token is refused
with `ListenerConfigError` (spec 6.2).

Clients then send:

```
Authorization: Bearer <token>
```

`--token` falls back to `$SUBAGENT_MCP_TOKEN` (useful for service managers).
Rotating the token (GUI **Regenerate**, or `POST /listener/regenerate-token`)
keeps the same host/port and makes the old token fail with 401 immediately.

### IP allowlist

Optional and applied to **every** request, health included:

```bash
subagent-mcp --daemon --host 0.0.0.0 --token "$TOKEN" \
  --allow-ip 192.168.1.0/24 --allow-ip 2001:db8::/32
```

Entries are IPs or CIDR blocks, IPv4 or IPv6. The check uses the **direct peer
address** (`scope["client"]`), not `X-Forwarded-For`. When TLS terminates at a
reverse proxy, the peer is the proxy, so allowlist the proxy's address (or do
source filtering at the firewall). Invalid CIDRs fail at startup.

### TLS

TLS is **never terminated in the app** (spec 6.2). Put a TLS-terminating
reverse proxy in front of the listener and tell the server that it is fronted
(`--tls-terminated`) to silence the "no TLS" warning.

nginx (SSE needs buffering off and a long read timeout):

```nginx
server {
    listen 443 ssl;
    server_name mcp.example.com;
    ssl_certificate     /etc/letsencrypt/live/mcp.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mcp.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
```

Caddy:

```caddyfile
mcp.example.com {
    reverse_proxy 127.0.0.1:8765 {
        flush_interval -1
    }
}
```

Without `proxy_buffering off` / `flush_interval -1`, SSE events arrive in
bursts and the GUI's telemetry looks frozen. See
[Troubleshooting](troubleshooting.md#sse-reconnects-or-stalls).

## 2. The Admin API

The Admin API is the GUI's control surface. It is **loopback-only by design**:
`AdminSettings` refuses any non-loopback bind, so it can never be reached from
the network even if you pass a routable address.

| Setting | Default | Notes |
| :-- | :-- | :-- |
| Bind | `127.0.0.1` only | No option to widen it. |
| Port | `8766` (`0` = ephemeral) | A second daemon's admin port collision is non-fatal. |
| Auth | none | Add `--admin-token` / `$SUBAGENT_MCP_ADMIN_TOKEN` for defense in depth. |
| Open paths | `/health` | Everything else requires the token when one is set. |

The Admin API can start/stop the listener, edit profiles, read query details
(prompts and responses) and cancel queries. **Do not port-forward it**, do not
put it behind a public reverse proxy, and do not run untrusted local users on
the same account. The bearer token is a second lock, not a substitute for
loopback-only exposure.

## 3. Secrets

* API keys live in the OS credential store: Windows Credential Manager, macOS
  Keychain, Linux Secret Service. Profile JSON stores only
  `keyring_ref` (`keyring://subagent-mcp/<profile-id>`), never the key.
* `config key set` prompts without echo (or reads `--stdin` in scripts); the CLI
  never prints the value.
* Exports strip keys by default. `--embed-api-keys` requires a password and
  writes a Fernet-encrypted bundle (PBKDF2 key derivation). Treat encrypted
  bundles as secrets.
* On headless Linux the keyring may be unavailable. The fallback
  `SUBAGENT_MCP_KEYRING_BACKEND=memory` keeps keys **in process memory only**:
  they are lost when the process exits and are not shared with the daemon.
  Use it for tests and single-process runs, not as a production secret store.
* `--config-dir` changes where profiles and `state.json` live. It does not
  change where keys are stored (the keyring is per-user).

## 4. Files and attachments

* `file_io.allowed_read_dirs` restricts `path` attachments. An empty list
  applies the default policy (the current working directory); set it explicitly
  for a daemon that reads user files.
* `file_io.max_inline_base64_bytes` (default 4 MB) caps inline base64
  attachments so a client cannot bloat JSON-RPC payloads.
* `url` attachments are downloaded by the server with an **SSRF guard**: only
  http/https, redirects re-checked hop by hop, and
  private/loopback/link-local/reserved/multicast addresses rejected. The guard
  exists for trusted-network exceptions but is on by default; leave it on for
  any server that accepts prompts from an LLM.
* Output artifacts are written under `file_io.output_dir` (or the platform data
  directory) in a per-request directory; filenames are sanitized.

## 5. Deployment checklist

- [ ] The MCP listener binds a specific interface, not `0.0.0.0`, unless you
      need LAN access.
- [ ] Any non-loopback bind has a bearer token, stored outside the profile JSON.
- [ ] A TLS-terminating proxy fronts every non-loopback bind
      (`--tls-terminated` set).
- [ ] The proxy disables buffering and allows long-lived SSE connections.
- [ ] The Admin API port is firewalled / not exposed; ideally `--admin-token` is
      set as well.
- [ ] `file_io.allowed_read_dirs` is an explicit allowlist, not the default.
- [ ] Keys are in the OS keyring; exports are either key-free or encrypted.
- [ ] Daemon logs (GUI: user log dir; CLI: stdout/stderr) are readable only by
      the service account.
- [ ] Token rotation is part of offboarding: regenerate, update clients, verify
      the old token gets 401.
