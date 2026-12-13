# Security policy

## Supported versions

Melo Vault is currently in pre-1.0 development (`0.5.x`). Security fixes target the latest minor release on the `main` branch.

| Version | Supported |
| --- | --- |
| 0.5.x | Yes |
| < 0.5.0 | No |

## Security model

Melo Vault is designed for single-owner, private self-hosted deployments. It enforces these boundaries by default:

- **Private local storage**: The data directory (`~/.melo-vault` or `--home`) requires mode `0700` and owner-only regular files (`0600`). Symlinks and unexpected hard links are rejected.
- **Loopback-only services**: Navidrome (`127.0.0.1:4533`) and the companion relay (`127.0.0.1:4534`) bind to loopback only. Remote access must go through Tailscale Serve or a TLS reverse proxy explicitly configured via `runtime/private.url` or `runtime/public.url`.
- **Strict web origin and session controls**: CORS is disabled. State-changing `POST /api/*` routes require `application/json` and matching `Host` and `Origin` headers. Sessions use `HttpOnly` and `SameSite=Strict` cookies (plus `Secure` on HTTPS origins), rate-limited login, and immediate revocation when `listener.password` changes or loses `0600` permissions.
- **Zero external frontend dependencies**: The companion web UI serves only whitelisted static assets with no external fonts, scripts, remote artwork, inline scripts, or inline event handlers.
- **Path and integrity defenses**: Local audio analysis, lyric acquisition, and SSH original sync use `O_NOFOLLOW`, reject symlinks and path traversal, and verify SHA-256 digests before installing synced files or offline browser caches.
- **No secret leakage**: Local filesystem `path` fields, credentials, and raw upstream responses are excluded from API responses, CLI previews, and logs.

## Out of scope

- Exposing Navidrome or the relay port directly to the public internet without TLS and access controls.
- Multi-tenant deployments sharing one Melo Vault data directory across untrusted users.
- Attacks requiring local root or OS-user compromise on the host running Melo Vault.

## Reporting a vulnerability

Do not open a public GitHub issue for security vulnerabilities.

Send a report directly to **leozhou.tech@gmail.com** with:

- A description of the issue and the affected files or endpoints.
- Steps to reproduce or a minimal proof of concept.
- Impact assessment and any suggested fix.

Expect an initial response within 7 days. Once confirmed and patched, a release note will be published in `CHANGELOG.md`.
