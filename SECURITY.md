# Security Policy

## Reporting a Vulnerability

Please report security vulnerabilities privately through GitHub Private
Vulnerability Reporting / Security Advisories for this repository:

<https://github.com/jaxver/orca-factory/security/advisories/new>

Do not open a public issue for security-sensitive reports. Include a concise
description, reproduction steps, and affected version or commit so the report
can be evaluated and addressed promptly.

## Threat Model Notes

- `orca-factory` invokes `gh`, `git`, and configured agent CLIs (Orca / `pi`)
  using local credentials from environment variables such as `FACTORY_GH_TOKEN`.
  Tokens are never logged and are redacted in distress reports and verification
  records via `orca_factory._scrub.scrub_text`.
- Automated builds execute inside isolated worktrees under `FACTORY_WORKTREE_ROOT`
  or `FACTORY_ORCA_ROOT` and open non-draft pull requests for human review; the
  factory never merges PRs automatically.
- Only run the factory against trusted repositories, plans, and configured
  runner hosts.
