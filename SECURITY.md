# Security

Do not commit local/production environment files, private keys, client credentials, databases, backups, logs, or browser traces. Only blank example templates belong in source control.

The local pre-commit hook checks sensitive filenames and runs Gitleaks on staged changes. Install Gitleaks v8.30.1, then run `git config core.hooksPath .githooks`. On Linux/macOS also run `chmod +x .githooks/pre-commit`; preserve its executable mode in the initial commit. This workspace already has the hook enabled.

The security workflow scans files and full history using an official Gitleaks release with a pinned checksum. Check the latest GitHub Actions run before deployment.

Never paste live keys into an issue or chat. Use local environment configuration or your deployment platform's secret store. Remove sensitive values before sharing diagnostics. Test fixtures and CI-only example credentials must not become production credentials.
