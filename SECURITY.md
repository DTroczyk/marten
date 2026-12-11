# Security policy

Marten executes arbitrary scripts by design. Its security model (spec §7) relies on access control: run it only on a trusted network (LAN or VPN) and never expose it directly to the internet.

## Reporting a vulnerability

Please report vulnerabilities **privately** through [GitHub Security Advisories](https://github.com/DTroczyk/marten/security/advisories/new) ("Report a vulnerability" on the Security tab). Do not open a public issue.

Include what you found, how to reproduce it and the version or commit. You will get an answer within 7 days. Fixed vulnerabilities are disclosed in a security advisory and the changelog, with credit if you wish.

## Supported versions

Marten is pre-release. Until v1.0, only the latest commit on `main` receives fixes. A support policy for released versions will be published with v1.0.
