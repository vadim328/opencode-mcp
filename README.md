# opencode-mcp

Installable user-local Python package that exposes exactly four MCP tools:
`run_task`, `task_status`, `inspect_changes`, and `cancel_task`.

## Prerequisites

- Python 3.10 or newer.
- The [OpenCode CLI](https://opencode.ai/) available as `opencode`.
- A model provider supported by OpenCode. The setup command below configures an
  LM Studio-compatible endpoint. Ollama and other providers can be used by
  configuring them in OpenCode directly; `opencode-mcp setup opencode` does not
  configure those providers.
- One or more supported MCP clients: Cursor, Claude Code, or Codex CLI.

Start the local model server and load the selected model before running
diagnostics or delegating work.

## Install from GitHub

The recommended installation is an isolated
[pipx](https://pipx.pypa.io/) environment:

```sh
pipx install git+https://github.com/vadim328/opencode-mcp.git
pipx ensurepath
```

Restart the shell after `pipx ensurepath`, then verify:

```sh
opencode-mcp --version
```

If `pipx` is unavailable, an equivalent manual virtual environment is:

```sh
python3 -m venv ~/.local/share/opencode-mcp/venv
~/.local/share/opencode-mcp/venv/bin/pip install \
  git+https://github.com/vadim328/opencode-mcp.git
mkdir -p ~/.local/bin
ln -sf ~/.local/share/opencode-mcp/venv/bin/opencode-mcp ~/.local/bin/opencode-mcp
```

Make sure `~/.local/bin` is on `PATH`; for example, add this to the shell
profile and restart the shell:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

## New project quick start

Configure each MCP client globally once as described below. Then initialize only
the delegation policies in a new project:

```sh
mkdir my-project
cd my-project
opencode-mcp init . --client cursor
```

`init` writes project policy only. It does **not** create project MCP
configuration and does not change the global OpenCode worker, model, or provider.
The global MCP setup remains shared across projects.

Choose one or more clients with a repeatable or comma-separated `--client`:

```sh
opencode-mcp init . --client claude
opencode-mcp init . --client codex
opencode-mcp init . --client cursor,claude
opencode-mcp init . --client all
```

With no path, the current directory is used. With no `--client`, the predictable
default is `all`, which creates policies for Cursor, Claude Code, and Codex.
Use a client-specific option when you do not want all three policy files.
`--dry-run` reports what would be created or updated without writing anything.
Repeated runs are idempotent.

## First-time setup

Configure OpenCode for the default LM Studio model and endpoint, then configure
the MCP clients you use:

```sh
opencode-mcp setup opencode \
  --model lmstudio/qwen3-coder-30b-a3b-instruct \
  --endpoint http://127.0.0.1:1234/v1

opencode-mcp setup cursor --global
opencode-mcp setup claude --global --with-policy
opencode-mcp setup codex --global
```

Cursor global setup writes `~/.cursor/mcp.json` and resolves the workspace using
the MCP `roots/list` capability. Cursor does not reliably expand
`${workspaceFolder}` in user-level MCP configuration. Claude global setup writes
the documented user-scoped `~/.claude.json`; Claude passes
`CLAUDE_PROJECT_DIR` to the server. Codex global setup writes a managed table
inside `~/.codex/config.toml`.

Codex has no reliable documented global `AGENTS.md` location, so global setup
installs MCP access but not orchestration policy. Add policy to a specific
project with:

```sh
opencode-mcp setup codex --project /path/to/repo --with-policy
```

To configure all three clients globally and configure OpenCode in one command:

```sh
opencode-mcp setup all
```

`setup all` configures Cursor, Claude, and Codex at global scope, then applies
the default LM Studio OpenCode configuration. It does not install policy unless
`--with-policy` is supplied; at global scope policy can only be installed for
Claude. Use `--model` and `--endpoint` to override the OpenCode defaults.

Use `--project PATH` instead of `--global` for project-scoped client
configuration. Setup commands support `--dry-run`. Existing JSON/TOML settings
and unrelated MCP servers are preserved, and a timestamped adjacent backup is
created before each real change.

## MCP access and orchestration policy

MCP configuration gives a client access to the four tools. Policy tells the
client when and how to delegate safely; these are separate concerns.

- Claude `--with-policy` merges a managed block into global
  `~/.claude/CLAUDE.md` or project `CLAUDE.md`.
- Codex policy is supported only in a project's `AGENTS.md`.
- `opencode-mcp init --client cursor` creates the project rule
  `.cursor/rules/opencode-orchestrator.mdc`; it never creates project
  `.cursor/mcp.json`.

### Visible delegation audit

The managed policies require the client to make OpenCode use visible to the
user. Before delegation, it announces that delegation is starting. A real
delegation follows the MCP call chain `run_task` → `task_status` →
`inspect_changes`: the client reports the task ID returned by `run_task`, the
final task status, and the changes/diff and tests it independently verified. It
must not claim that OpenCode was used unless `run_task` succeeded and returned a
task ID. If suitable work is not delegated, the client briefly explains why.

Policy guidance is not hard runtime enforcement: the MCP server cannot force a
client to follow instructions. The generated policy nevertheless requires this
audit language so users can identify and verify claimed OpenCode use.

When the relevant files are known, scope the task with project-relative
`paths`:

```json
{
  "prompt": "Update validation and its focused tests",
  "timeout_seconds": 1800,
  "paths": ["src/validation.py", "tests/test_validation.py"]
}
```

Each accepted path maps to an OpenCode `run --file PATH` (`-f`) argument. Paths
must remain inside the project and must not traverse symlinks. Keep the list
narrow: do not attach the whole project, secrets, generated output, or vendor
trees. OpenCode 2.4.3 supports `--file`; it has no `--attach` flag.

## Use in new projects

Project MCP files are not required after global MCP setup:

- Cursor: open the project folder.
- Claude Code: run `cd /path/to/project && claude`.
- Codex CLI: run `cd /path/to/project && codex`.

Run `opencode-mcp init` when you want the supported clients to apply the managed
delegation workflow automatically in that project.

After upgrading the package, rerun init to update existing managed policies
without duplicating blocks:

```sh
opencode-mcp init /path/to/project --client all
```

The server uses the client's single local workspace root when available,
Claude's `CLAUDE_PROJECT_DIR`, or the launch directory. A Git repository is
recommended because a detected working directory is normalized to its Git
top-level.

## Verify the installation

```sh
opencode-mcp status
cd /path/to/project
opencode-mcp doctor --client all
```

`status` reports the package, OpenCode, and global client configuration.
`doctor` checks the package, OpenCode, configured LM Studio endpoint/model,
worker agent, MCP handshake, and client configuration. In Cursor, reload the
window after setup, then open **Settings → MCP** and confirm that
`opencode-worker` is enabled and exposes exactly:

- `run_task`
- `task_status`
- `inspect_changes`
- `cancel_task`

## Server and compatibility

```sh
opencode-mcp serve --project-root /path/to/repo
opencode-mcp --project-root /path/to/repo  # old syntax remains supported
```

When `--project-root` is omitted the server first honors
`OPENCODE_MCP_PROJECT_ROOT`, `CLAUDE_PROJECT_DIR`, or legacy `PROJECT_ROOT`.
Otherwise it asks the connected MCP client for its roots when a tool is invoked.
Exactly one local file root is required. If roots are unsupported, a non-home
launch directory is used and normalized to its Git top-level when applicable.
The home directory, filesystem root, remote roots, and ambiguous multi-root
sessions are rejected rather than guessed.

No runtime files are loaded from a project. Persistent task state remains under
the user's application-data directory.

## Generic MCP clients

```sh
opencode-mcp config generic --json
```

Copy the resulting `opencode-worker` entry into the client's MCP configuration.
It launches `opencode-mcp serve`; start the client in the workspace, provide
`CLAUDE_PROJECT_DIR`, or append `--project-root /absolute/path` to its arguments.

## Update and remove

Upgrade a pipx installation:

```sh
pipx upgrade opencode-mcp
```

If the direct Git URL is not retained by the installed pipx version, reinstall
from it:

```sh
pipx install --force git+https://github.com/vadim328/opencode-mcp.git
```

Remove only this package's global server entries:

```sh
opencode-mcp remove cursor --global --yes
opencode-mcp remove claude --global --yes
opencode-mcp remove codex --global --yes
```

For project-scoped configuration, replace `--global` with
`--project /path/to/repo`. `uninstall-config` is an alias of `remove`. These
commands remove only the managed MCP entry; they do not remove policy blocks.

Then uninstall a pipx installation:

```sh
pipx uninstall opencode-mcp
```

For the manual virtual-environment installation, remove its launcher and
environment after removing client configuration:

```sh
rm ~/.local/bin/opencode-mcp
rm -rf ~/.local/share/opencode-mcp/venv
```

## Troubleshooting

- **`opencode-mcp: command not found`:** run `pipx ensurepath`, restart the
  shell, and confirm `~/.local/bin` is on `PATH`.
- **Cursor does not show the server:** reload the Cursor window after setup,
  then check **Settings → MCP**.
- **Wrong project or root error:** open or launch the client from the project
  root. Exactly one local root is required; ambiguous multi-root workspaces are
  rejected. Use project-scoped setup or `--project-root` when the client cannot
  provide a root.
- **Nested working directory:** initialize or use a Git repository so the
  server can normalize paths to the repository top-level.
- **Provider/model check fails:** start the local provider, verify its endpoint
  and loaded model, and rerun `doctor` with matching `--endpoint` and `--model`.
- **Worker reaches its output limit before editing:** provide narrow `paths` and
  instruct it to inspect, edit, and run tests through tool calls before giving a
  detailed explanation or final report. If relevant paths are not yet known,
  find them first or delegate a narrow read-only discovery task.

## Migration from the one-file installation

The package replaces the old `server.py` launcher but keeps the executable path,
state layout, server behavior, environment variables, and legacy command syntax.
After global Cursor setup, remove a duplicate project entry only after backing up
`.cursor/mcp.json`; otherwise leave it and reload Cursor.
