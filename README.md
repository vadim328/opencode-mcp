# opencode-mcp

Installable user-local Python package that exposes exactly four MCP tools:
`run_task`, `task_status`, `inspect_changes`, and `cancel_task`.

## Install

Build and install into an isolated environment:

```sh
python -m build
python -m venv ~/.local/share/opencode-mcp/venv
~/.local/share/opencode-mcp/venv/bin/pip install dist/opencode_mcp-*.whl
ln -sf ~/.local/share/opencode-mcp/venv/bin/opencode-mcp ~/.local/bin/opencode-mcp
```

No runtime files are loaded from a project. Persistent task state remains under
`~/Library/Application Support/opencode-mcp/projects/<root-hash>/` on macOS.

## Setup

```sh
opencode-mcp setup cursor --global
opencode-mcp setup claude --global
opencode-mcp setup codex --global
opencode-mcp setup all
opencode-mcp setup opencode \
  --model lmstudio/qwen3-coder-30b-a3b-instruct \
  --endpoint http://127.0.0.1:1234/v1
```

Use `--project PATH` instead of `--global` for project scope. All setup commands
support `--dry-run`. Existing JSON/TOML settings and unrelated MCP servers are
preserved; a timestamped adjacent backup is created before each real change.

Cursor global setup writes `~/.cursor/mcp.json` and resolves the workspace using
the MCP `roots/list` capability. (Cursor does not reliably expand
`${workspaceFolder}` in user-level MCP configuration.) Claude global setup writes
the documented user-scoped `~/.claude.json`; Claude passes `CLAUDE_PROJECT_DIR`
to the server. Codex setup writes only a marked table inside the documented
`~/.codex/config.toml`.

Optional orchestration policy:

```sh
opencode-mcp setup claude --global --with-policy
opencode-mcp setup codex --project /path/to/repo --with-policy
```

Claude policy is merged into `~/.claude/CLAUDE.md` with managed markers. Codex
policy is only installed project-locally in `AGENTS.md`; no undocumented global
rules path is invented. Cursor User Rules are UI-managed, so setup changes only
MCP configuration.

## Server and compatibility

```sh
opencode-mcp serve --project-root /path/to/repo
opencode-mcp --project-root /path/to/repo  # old syntax remains supported
```

When `--project-root` is omitted the server first honors
`OPENCODE_MCP_PROJECT_ROOT`, `CLAUDE_PROJECT_DIR`, or legacy `PROJECT_ROOT`.
Otherwise it asks the connected MCP client for its roots when a tool is invoked.
Exactly one local file root is required. If roots are unsupported, a non-home
launch directory is used (and normalized to its Git top-level when applicable).
The home directory, filesystem root, remote roots, and ambiguous multi-root
sessions are rejected rather than guessed.

## Generic clients and diagnostics

```sh
opencode-mcp config generic
opencode-mcp config generic --json
opencode-mcp status
opencode-mcp doctor --client all --project-root /path/to/repo
```

The generic config launches `opencode-mcp serve`; start the client in the
workspace or add `--project-root /absolute/path`.

Remove only this package's server entry:

```sh
opencode-mcp remove cursor --global --yes
opencode-mcp uninstall-config codex --project /path/to/repo --yes
```

## Migration from the one-file installation

The package replaces the old `server.py` launcher but keeps the executable path,
state layout, server behavior, environment variables, and legacy command syntax.
After global Cursor setup, remove a duplicate project entry only after backing up
`.cursor/mcp.json`; otherwise leave it and reload Cursor.
