# Skyfall V4 — development release notes

## Unreleased — M29 packaging and operational hardening

This branch adds the first implementation of the M29 delivery path:

- Per-user Windows PowerShell installer and uninstaller, with application/runtime separation from user data.
- Versioned Windows/Python 3.11 dependency lock generated during release packaging.
- Third-party dependency metadata inventory with explicit manual review for missing licence metadata.
- Startup preflight for Python/platform, data-directory writability, free storage, SQLite integrity and loopback Ollama readiness.
- Strict runtime config validation, including PRIVATE default, loopback-only Ollama and the USD 1/month configured cloud-budget ceiling.
- Windows Credential Manager-only provider secret access, preserving the existing Skydive-Lite credential namespace.
- Rotating UTF-8 logs with best-effort credential redaction.
- Verified SQLite online backup before V4 schema migration.
- M27 persistent Central Host and secure Named Pipe IPC with an official MCP SDK v2 Gateway; the installed MCP launcher invokes the Gateway and does not instantiate a second Host.
- Explicit supported-app compatibility matrix and installer/upgrade/uninstall guidance.

### Important limitations

This is development work, not a production release. The archive is not signed, the package lock does not include hashes, generated licence metadata still needs manual review, and the PowerShell install/rollback path needs a clean Windows acceptance run. M27's persistent Central Host and MCP Gateway are included on the consolidated integration branch. The Host must still be started separately; automatic service/task registration and a signed installer are not included. No universal app compatibility is claimed.
