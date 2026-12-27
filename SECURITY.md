# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in **self-healing-api**, please do **not** open a public issue containing exploit details.

Instead, report it privately via GitHub Security Advisories on the repository:
https://github.com/naveenkrishna-114/self-healing-api/security/advisories/new

Include:
- Affected version / commit hash
- Steps to reproduce or minimal proof of concept
- Potential impact and suggested remediation (if known)

## Built-In Security Guarantees

- **Credential Masking:** `SecretMasker` redacts sensitive headers (`Authorization`, `X-Api-Key`, `X-Auth-Token`, `Cookie`, `Set-Cookie`, `Proxy-Authorization`, `X-Forwarded-For`) and sensitive query parameters (`api_key`, `token`, `secret`, `password`, etc.) with `***MASKED***` before logs, events, or exported reports.
- **TLS Verification:** Enabled by default (`verify_ssl=True`) in `HTTPXTransport`.
- **Safe Method Discovery:** `method_detector.py` sends only read-only `GET` (for OpenAPI specs) and `OPTIONS` requests — never `POST`, `PUT`, `PATCH`, or `DELETE`.
- **Idempotency Safeguards:** Non-idempotent retries without an `Idempotency-Key` are blocked in strict mode (`auto_generate=False`).
- **AI Compatibility Gate:** Schema mapping suggestions require explicit approval before taking effect.
