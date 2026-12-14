# Runbook: install and upgrade from a release

Install and upgrade `agentic-co` from the artifacts attached to a tagged GitHub
Release. No clone, no build. For a first node after installing, continue with
[`docs/install.md`](../install.md) section 2.

## What a release contains

| Asset | Purpose |
|---|---|
| `agentco_harness-X.Y.Z-py3-none-any.whl` | the runtime |
| `agentco_harness-X.Y.Z.tar.gz` | source distribution |
| `install.sh` | the installer |
| `SHA256SUMS` | digests of the three files above |

The installer and `agentic-co upgrade` both verify the wheel against
`SHA256SUMS` before installing anything, and stop on a mismatch.

## Requirements

- macOS, Linux, or WSL2 on Windows (see [WSL2](#wsl2))
- `curl`, `git`, and `sha256sum` or `shasum`
- `uv`, or `python3` 3.11+ with the `venv` module
- Network access to `github.com`

`git` is needed because the runtime depends on the hub client package
`agentco`, which is pinned to a commit of `agentic-co/agentic-co-hub` in
`pyproject.toml` (a direct reference; it cannot be published to PyPI as is).
The release wheel carries that reference, so the installer resolves the package
from GitHub at install time. This changes when the hub publishes a version.

## Install

Latest release:

```sh
curl -fsSL https://github.com/agentic-co/agentic-co-harness/releases/latest/download/install.sh | sh
```

A specific release:

```sh
curl -fsSL https://github.com/agentic-co/agentic-co-harness/releases/download/v1.0.0/install.sh | sh -s -- --version v1.0.0
```

Options: `--version vX.Y.Z`, `--bin-dir DIR` (default `~/.local/bin`).
Environment: `AGENTIC_CO_HOME` (default `~/.agentic-co`; the virtualenv is
`$AGENTIC_CO_HOME/venv`).

Check: `agentic-co --version` prints `agentic-co X.Y.Z`. If the command is not
found, add the bin dir to `PATH`:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

The script is idempotent. Re-running it reuses the virtualenv, does nothing when
the requested version is already installed, and refuses to overwrite a regular
file at `<bin-dir>/agentic-co`. It never reads or writes a node's `config.yaml`,
tasks, credentials or env files.

## Upgrade

```sh
agentic-co upgrade --dry-run          # show the plan, change nothing
agentic-co upgrade                    # latest release
agentic-co upgrade --version v1.0.1   # a specific release (also a downgrade)
```

The command downloads the wheel and `SHA256SUMS`, verifies the digest, installs
the wheel into the environment it runs from, then runs `agentic-co doctor` from
the new code. Its exit code is `doctor`'s (see `agentic-co doctor --help`), so a
broken node is reported even when the upgrade itself succeeded. Run it from the
node directory (or pass `-c config.yaml`) so `doctor` checks the right node.

### Restarting long-running processes

The runtime does not install or manage any service itself; there is nothing for
`upgrade` to restart on its own. Two cases:

- **Scheduled `agentic-co cycle` jobs** (launchd, systemd timers, cron): each
  run starts a fresh process, so the next run uses the new code. Do nothing.
- **A long-running `agentic-co daemon`** that you supervise: it keeps running the
  old code until restarted. Name the restart command and `upgrade` runs it after
  the install succeeds and before `doctor`:

```sh
agentic-co upgrade --restart 'systemctl --user restart my-daemon'
agentic-co upgrade --restart 'launchctl kickstart -k gui/$(id -u)/com.example.daemon'
```

`--restart` is repeatable. Nothing is restarted unless you name it.

### If an upgrade fails

- Digest mismatch or missing asset: nothing was installed. Re-run; if it persists,
  do not install, and report it.
- Install error: the previous version stays unless the installer reports a partial
  change. Pin it back with `agentic-co upgrade --version vPREVIOUS`.
- `doctor` reports BROKEN findings: read them; the upgrade itself completed.

`upgrade` refuses to run when the install is not inside a virtualenv (for
example a system Python). Use `install.sh`, or the tool that installed it.

## Uninstall

```sh
rm -f ~/.local/bin/agentic-co
rm -rf ~/.agentic-co
```

Node directories are separate and are not removed.

## WSL2

Use a WSL2 distribution (Ubuntu is fine) and run everything inside it, from the
Linux shell, not from PowerShell:

```sh
sudo apt-get update && sudo apt-get install -y curl git python3 python3-venv
curl -fsSL https://github.com/agentic-co/agentic-co-harness/releases/latest/download/install.sh | sh
```

Keep nodes on the Linux filesystem (under `~`), not under `/mnt/c`: file locking
and permissions behave correctly there.

## Maintainers: cutting a release

1. Set the same version in `pyproject.toml` and `agentco_harness/__init__.py`
   (a test enforces they match) and update `CHANGELOG.md`.
2. Merge to `main` with CI green.
3. `git tag vX.Y.Z && git push origin vX.Y.Z`.

`.github/workflows/release.yml` runs the tests, checks the tag equals the
`pyproject.toml` version, builds the wheel and sdist, writes `SHA256SUMS`, and
creates the Release with all four assets attached.
