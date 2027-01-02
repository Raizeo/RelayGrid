# Security Policy

## Reporting a Vulnerability

Please do not disclose security vulnerabilities through public GitHub issues.

Report suspected vulnerabilities privately through GitHub's
Security Advisories feature.

Include:

- A description of the vulnerability.
- Steps to reproduce it.
- Potential impact.
- Suggested mitigation, if available.

Please avoid publicly disclosing vulnerabilities until they have
been investigated and addressed.

## Outbound Webhook SSRF Protection

RelayGrid's delivery worker enforces outbound network policy protections via `app/delivery/network_policy.py`:

- **HTTPS by default:** Only `https://` destinations are permitted unless `ALLOW_INSECURE_HTTP_DESTINATIONS=true` is explicitly configured for local development.
- **No redirects or proxy bypass:** Outbound requests disable HTTP redirects (`follow_redirects=False`) and ignore environment proxy variables (`trust_env=False`).
- **Private and metadata IP blocking:** Loopback, private (RFC 1918 / ULA), link-local, cloud metadata (`169.254.169.254`, `metadata.google.internal`), multicast, unspecified, reserved, CGNAT, and IPv4-mapped IPv6 addresses (including decimal, octal, and hex IP encodings) are rejected. Mixed public/private DNS responses are also rejected.
- **DNS-rebinding defense (IP pinning):** Hostnames are resolved once, all returned addresses are validated, and the TCP socket connects directly to the validated IP while preserving the original `Host` header, TLS SNI, and certificate hostname verification.
- **DNS limits and cache:** A lookup ends after `DELIVERY_DNS_TIMEOUT_SECONDS`. The DNS cache is off by default and keeps answers for at most 60 seconds. It stores an answer only if every address passed the policy, and checks the addresses again each time it uses one.
- **Explicit allowlist:** Internal targets such as local Docker Compose services can be opted in explicitly via `DELIVERY_ALLOWED_HOSTS` (e.g., `api:8000`).

