# Security Policy

## Scope & Architecture

- The audit dashboard (`logger/dashboard.py` and `logger/desktop_app.py`) is **read-only** and binds strictly to loopback (`127.0.0.1`) by default.
- Snapshot filenames passed to `/api/snapshot` are validated against a strict regex (`^[a-z]+_\d{8}T\d{6}Z\.pb$`) to prevent path traversal.
- The frontend loads **no external scripts, stylesheets, fonts, or images**.
- No credentials, tokens, or API keys are required or stored; all MARTA GTFS / GTFS-RT URLs are public transit feeds.

## Reporting a Vulnerability

Please do **not** open a public issue with sensitive details. Instead, report security concerns privately through GitHub's **Security Advisories** feature on this repository (if enabled) or contact the repository maintainer directly via GitHub.
