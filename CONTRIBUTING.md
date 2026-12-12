# Contributing to netcoredbg-mcp

## Development setup

The Python package targets Python 3.10 or later. The complete GUI automation stack runs on Windows.

```powershell
git clone https://github.com/thebtf/netcoredbg-mcp.git
cd netcoredbg-mcp
uv sync --locked --extra dev
uv run --no-sync netcoredbg-mcp --version
```

## Local development and tests

```powershell
# Server entry point
uv run --no-sync netcoredbg-mcp --help
uv run --no-sync netcoredbg-mcp --version

# Focused Python tests
uv run --no-sync pytest tests/test_server_smoke.py -q
uv run --no-sync pytest tests/test_client.py tests/test_session.py -q

# Lint touched Python files
uv run --no-sync ruff check <changed-python-files>
```

### Manual smoke tests

The Windows smoke suite opens real fixture windows and sends input. The three fixtures are `SmokeTestApp`, `WpfSmokeApp` and `AvaloniaSmokeApp`. Missing WPF output prevents the hover scenario from running. A failed Avalonia build is `INVALID_SETUP`.

```powershell
dotnet build tests/fixtures/SmokeTestApp -c Debug
dotnet build tests/fixtures/WpfSmokeApp -c Debug
dotnet build tests/fixtures/AvaloniaSmokeApp -c Debug
$env:NETCOREDBG_PATH = "C:\Tools\netcoredbg\netcoredbg.exe"
uv run --no-sync python tests/smoke_test_manual.py --list
uv run --no-sync python tests/smoke_test_manual.py
```

## Documentation

- `README.md` is the English source for `README.ru.md`. Both editions share the same structure.
- `CHANGELOG.md` contains release history. `RELEASE_NOTES.md` describes the current published release.

## Sensitive data

Never commit:

- `.mcp.json`, `.netcoredbg-mcp.launch.json`, `.env`, logs, dumps, or local MCP
  client configuration.
- Credentials, tokens, API keys, connection strings, private hostnames, server
  inventories, or downstream project paths.
- Real user or company data in tests, docs, comments, fixtures, screenshots, or
  examples.

Use generic paths such as `C:\Work\MyDotNetApp` and
`C:\Tools\netcoredbg\netcoredbg.exe`. Launch profiles should inherit only the
environment values they need; never write secret values into repository files.

### Local SonarQube credentials

The exact-head SonarQube runner has one local credential source:
`<coordination-root>/.env`, where `coordination-root` is the parent of `git
rev-parse --git-common-dir`. It is gitignored and may contain only
`SONAR_HOST_URL`, `SONAR_TOKEN`, and `SONAR_READ_TOKEN`. The runner reads it
through a verified no-follow file object. On Windows, the reader rejects reparse
points, a non-owner SID, a missing or unprotected DACL, and any allow ACE for a
different SID. On other platforms, it requires the current user to own a regular
file with no group or other permission bits.

`SONAR_HOST_URL` declares the authoritative credential-free `http` or `https`
origin. The runner accepts a pathless origin or a root `/` suffix and canonicalizes
both to `scheme://netloc`; it does not upgrade or rewrite the configured scheme
or authority. It rejects non-root paths, queries, fragments, userinfo, and invalid
ports. Explicit values in the runner's parent process
override the corresponding `.env` values only when their names use the exact
canonical casing. The runner rejects every other `SONAR_*` input and removes
every case variant from child environments. It refuses a scanner worktree that
contains `.env`, a symbolic link, or another reparse point, including the root.
Never set `SONAR_ADMIN_TOKEN`: the runner rejects that source. See
[`docs/SONARQUBE-ONBOARDING.md`](docs/SONARQUBE-ONBOARDING.md) for one-time
project-token creation, configured-origin and scanner-argv redaction, and the
post-release exact-SHA audit command and role metadata.

## Branches, commits, and pull requests

Source code and commit messages use English.
Changes reach `main` through reviewed pull requests. Commit subjects use `type(scope): description`, for example `fix(dap): preserve null launch environment values`.

## Release boundary

Maintainers own versioning and publication. The [release protocol](docs/RELEASE-PROTOCOL.md) covers installed behavior, independent review, immutable tags, publication and recovery. [SonarQube](docs/SONARQUBE-ONBOARDING.md) is a post-publication audit.
