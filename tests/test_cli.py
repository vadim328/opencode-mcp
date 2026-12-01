from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from opencode_mcp import configuration
from opencode_mcp.configuration import SERVER_NAME


COMMAND = os.environ.get("OPENCODE_MCP_TEST_COMMAND", "opencode-mcp")

AUDIT_CLAUSES = (
    "delegation is starting",
    "report the returned task ID",
    "report the final",
    "changes/diff and tests you independently verified",
    "do not delegate it, briefly explain why",
    "unless `run_task` actually succeeded",
    "`run_task.paths`",
    "excluding the whole project",
    "read-only discovery",
    "inspect, edit, and test through tool calls first",
)

POLICY_2_1_1 = """OpenCode delegation policy:

- The client remains the orchestrator and is responsible for scope, safety, review,
  and the final answer.
- Delegate only bounded routine coding tasks suitable for the local worker.
- Before calling OpenCode, explicitly tell the user that delegation is starting.
- Before delegation, record baseline `git status --short` and relevant `git diff`;
  explicitly note when the project is not a Git repository.
- Use exactly: `run_task` → poll `task_status` → `inspect_changes` → review every
  change → run independent relevant tests.
- After `run_task`, report the returned task ID. After completion, report the final
  task status and which changes/diff and tests you independently verified.
- If a task fits this policy but you do not delegate it, briefly explain why.
- Never claim OpenCode was used unless `run_task` actually succeeded and returned
  a task ID.
- Never run a second worker task while one is queued, running, or cancelling.
- Never delegate secrets, credentials, production access, deploys, destructive
  operations, commits, pushes, Git history changes, or ambiguous security decisions.
- Give the worker narrow scope, acceptance criteria, relevant paths, and tests.
- Treat the worker report as evidence, not proof. Preserve unrelated user changes,
  and fix or revert unacceptable worker output.
"""


def run_cli(home: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(
        [COMMAND, *args], text=True, capture_output=True, env=env, check=check
    )


def test_help_version_generic(tmp_path: Path) -> None:
    assert "serve" in run_cli(tmp_path, "--help").stdout
    assert "2.1.2" in run_cli(tmp_path, "--version").stdout
    init_help = run_cli(tmp_path, "init", "--help").stdout
    assert "--client CLIENT" in init_help
    assert "Default: all." in init_help
    generic = json.loads(run_cli(tmp_path, "config", "generic", "--json").stdout)
    entry = generic["mcpServers"][SERVER_NAME]
    assert entry["args"] == ["serve"]


def test_cursor_merge_backup_idempotency_remove(tmp_path: Path) -> None:
    target = tmp_path / ".cursor" / "mcp.json"
    target.parent.mkdir()
    target.write_text(
        json.dumps({"mcpServers": {"foreign": {"command": "other"}}, "setting": 7})
    )
    first = run_cli(tmp_path, "setup", "cursor", "--global")
    assert "CHANGED" in first.stdout
    data = json.loads(target.read_text())
    assert data["mcpServers"]["foreign"]["command"] == "other"
    assert data["setting"] == 7
    assert SERVER_NAME in data["mcpServers"]
    assert data["mcpServers"][SERVER_NAME]["args"] == ["serve"]
    assert list(target.parent.glob("mcp.json.backup-*"))

    second = run_cli(tmp_path, "setup", "cursor", "--global")
    assert "UNCHANGED" in second.stdout
    before = target.read_text()
    dry = run_cli(tmp_path, "remove", "cursor", "--global", "--dry-run")
    assert "WOULD CHANGE" in dry.stdout
    assert target.read_text() == before
    run_cli(tmp_path, "remove", "cursor", "--global", "--yes")
    data = json.loads(target.read_text())
    assert SERVER_NAME not in data["mcpServers"]
    assert "foreign" in data["mcpServers"]


def test_malformed_json_no_data_loss(tmp_path: Path) -> None:
    target = tmp_path / ".cursor" / "mcp.json"
    target.parent.mkdir()
    original = "{ broken"
    target.write_text(original)
    result = run_cli(tmp_path, "setup", "cursor", "--global", check=False)
    assert result.returncode == 2
    assert "malformed JSON" in result.stderr
    assert target.read_text() == original
    assert not list(target.parent.glob("mcp.json.backup-*"))


def test_claude_codex_and_policy(tmp_path: Path) -> None:
    run_cli(tmp_path, "setup", "claude", "--global", "--with-policy")
    claude = json.loads((tmp_path / ".claude.json").read_text())
    assert SERVER_NAME in claude["mcpServers"]
    assert "BEGIN opencode-mcp" in (tmp_path / ".claude" / "CLAUDE.md").read_text()

    codex = tmp_path / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('model = "foreign"\n')
    run_cli(tmp_path, "setup", "codex", "--global")
    text = codex.read_text()
    assert 'model = "foreign"' in text
    assert f"[mcp_servers.{SERVER_NAME}]" in text
    run_cli(tmp_path, "remove", "codex", "--global", "--yes")
    text = codex.read_text()
    assert 'model = "foreign"' in text
    assert SERVER_NAME not in text


def test_malformed_codex_toml_no_data_loss(tmp_path: Path) -> None:
    target = tmp_path / ".codex" / "config.toml"
    target.parent.mkdir()
    original = "[broken\n"
    target.write_text(original)
    result = run_cli(tmp_path, "setup", "codex", "--global", check=False)
    assert result.returncode == 2
    assert "malformed TOML" in result.stderr
    assert target.read_text() == original
    assert not list(target.parent.glob("config.toml.backup-*"))


def test_project_setup_and_dry_run(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    run_cli(tmp_path, "setup", "cursor", "--project", str(project), "--dry-run")
    assert not (project / ".cursor").exists()
    run_cli(tmp_path, "setup", "cursor", "--project", str(project))
    entry = json.loads((project / ".cursor" / "mcp.json").read_text())[
        "mcpServers"
    ][SERVER_NAME]
    assert entry["args"][-1] == str(project)


def test_setup_all_and_status(tmp_path: Path) -> None:
    run_cli(tmp_path, "setup", "all", "--dry-run")
    status = json.loads(run_cli(tmp_path, "status", "--json").stdout)
    assert {item["client"] for item in status["clients"]} == {
        "cursor",
        "claude",
        "codex",
    }


def test_doctor_flow(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    result = run_cli(
        tmp_path,
        "doctor",
        "--client",
        "cursor",
        "--project-root",
        str(project),
        "--json",
        check=False,
    )
    report = json.loads(result.stdout)
    assert report["checks"]["package"]["ok"]
    assert report["checks"]["handshake"]["tools"] == [
        "cancel_task",
        "inspect_changes",
        "run_task",
        "task_status",
    ]


@pytest.mark.parametrize(
    ("client", "relative"),
    [
        ("cursor", ".cursor/rules/opencode-orchestrator.mdc"),
        ("claude", "CLAUDE.md"),
        ("codex", "AGENTS.md"),
    ],
)
def test_init_fresh_project_for_each_client(
    tmp_path: Path, client: str, relative: str
) -> None:
    project = tmp_path / client
    project.mkdir()
    result = run_cli(tmp_path, "init", str(project), "--client", client)
    assert f"CREATED {project / relative}" in result.stdout
    policy = (project / relative).read_text()
    assert all(clause in policy for clause in AUDIT_CLAUSES)
    if client == "cursor":
        assert len(policy.splitlines()) <= 50
    assert not (project / ".cursor" / "mcp.json").exists()
    assert not (project / ".mcp.json").exists()
    assert not (project / ".codex").exists()


def test_init_all_default_and_idempotency(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    first = run_cli(tmp_path, "init", str(project))
    assert first.stdout.count("CREATED") == 3
    cursor = (project / ".cursor/rules/opencode-orchestrator.mdc").read_text()
    assert "alwaysApply: true" in cursor
    assert "run_task` → poll `task_status` → `inspect_changes" in cursor

    second = run_cli(tmp_path, "init", str(project))
    assert second.stdout.count("UNCHANGED") == 3
    assert not list(project.rglob("*.backup-*"))


def test_init_repeatable_and_comma_clients(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    run_cli(
        tmp_path,
        "init",
        str(project),
        "--client",
        "cursor,claude",
        "--client",
        "codex",
    )
    assert (project / ".cursor/rules/opencode-orchestrator.mdc").exists()
    assert (project / "CLAUDE.md").exists()
    assert (project / "AGENTS.md").exists()


def test_init_preserves_existing_guidance_and_creates_backups(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    claude = project / "CLAUDE.md"
    agents = project / "AGENTS.md"
    claude.write_text("# User Claude guidance\n")
    agents.write_text("# User Codex guidance\n")

    result = run_cli(tmp_path, "init", str(project), "--client", "claude,codex")
    assert result.stdout.count("UPDATED") == 2
    assert "# User Claude guidance" in claude.read_text()
    assert "# User Codex guidance" in agents.read_text()
    assert "BEGIN opencode-mcp managed policy" in claude.read_text()
    assert "BEGIN opencode-mcp managed policy" in agents.read_text()
    assert list(project.glob("CLAUDE.md.backup-*"))
    assert list(project.glob("AGENTS.md.backup-*"))


@pytest.mark.parametrize(
    ("client", "relative", "begin", "end"),
    [
        (
            "cursor",
            ".cursor/rules/opencode-orchestrator.mdc",
            "<!-- BEGIN opencode-mcp managed cursor policy -->",
            "<!-- END opencode-mcp managed cursor policy -->",
        ),
        (
            "claude",
            "CLAUDE.md",
            "<!-- BEGIN opencode-mcp managed policy -->",
            "<!-- END opencode-mcp managed policy -->",
        ),
        (
            "codex",
            "AGENTS.md",
            "<!-- BEGIN opencode-mcp managed policy -->",
            "<!-- END opencode-mcp managed policy -->",
        ),
    ],
)
def test_init_upgrades_old_policy_once_and_preserves_user_text(
    tmp_path: Path, client: str, relative: str, begin: str, end: str
) -> None:
    project = tmp_path / client
    target = project / relative
    target.parent.mkdir(parents=True)
    frontmatter = "---\nalwaysApply: true\n---\n" if client == "cursor" else ""
    target.write_text(
        f"{frontmatter}# User text before\n\n{begin}\n"
        f"{POLICY_2_1_1}"
        f"{end}\n\n# User text after\n"
    )

    first = run_cli(tmp_path, "init", str(project), "--client", client)
    assert f"UPDATED {target}" in first.stdout
    updated = target.read_text()
    assert "# User text before" in updated
    assert "# User text after" in updated
    assert all(clause in updated for clause in AUDIT_CLAUSES)
    backups = list(target.parent.glob(f"{target.name}.backup-*"))
    assert len(backups) == 1

    second = run_cli(tmp_path, "init", str(project), "--client", client)
    assert f"UNCHANGED {target}" in second.stdout
    assert target.read_text() == updated
    assert list(target.parent.glob(f"{target.name}.backup-*")) == backups


@pytest.mark.parametrize(
    ("client", "relative"),
    [
        ("cursor", ".cursor/rules/opencode-orchestrator.mdc"),
        ("claude", "CLAUDE.md"),
        ("codex", "AGENTS.md"),
    ],
)
def test_setup_with_policy_includes_audit_clauses(
    tmp_path: Path, client: str, relative: str
) -> None:
    project = tmp_path / client
    project.mkdir()
    run_cli(
        tmp_path,
        "setup",
        client,
        "--project",
        str(project),
        "--with-policy",
    )
    policy = (project / relative).read_text()
    assert all(clause in policy for clause in AUDIT_CLAUSES)


def test_init_dry_run_makes_no_changes(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    result = run_cli(tmp_path, "init", str(project), "--dry-run")
    assert result.stdout.count("WOULD CREATE") == 3
    assert list(project.iterdir()) == []


def test_init_migrates_known_legacy_cursor_rule(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    rules = project / ".cursor" / "rules"
    rules.mkdir(parents=True)
    legacy = rules / "orchestrator.mdc"
    legacy.write_text(
        "---\nalwaysApply: true\n---\nOpenCode run_task task_status inspect_changes\n"
    )

    result = run_cli(tmp_path, "init", str(project), "--client", "cursor")
    assert f"UPDATED {legacy}" in result.stdout
    migrated = legacy.read_text()
    assert "BEGIN opencode-mcp managed cursor policy" in migrated
    assert all(clause in migrated for clause in AUDIT_CLAUSES)
    assert list(rules.glob("orchestrator.mdc.backup-*"))
    assert not (rules / "opencode-orchestrator.mdc").exists()


def test_init_reports_conflicting_cursor_rule(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    rules = project / ".cursor" / "rules"
    rules.mkdir(parents=True)
    legacy = rules / "orchestrator.mdc"
    original = "---\nalwaysApply: true\n---\nUnrelated custom orchestration\n"
    legacy.write_text(original)

    result = run_cli(
        tmp_path, "init", str(project), "--client", "cursor", check=False
    )
    assert result.returncode == 2
    assert "second alwaysApply orchestrator rule" in result.stderr
    assert legacy.read_text() == original
    assert not (rules / "opencode-orchestrator.mdc").exists()


def test_init_malformed_managed_markers_do_not_modify_file(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    claude = project / "CLAUDE.md"
    original = "User content\n<!-- BEGIN opencode-mcp managed policy -->\nbroken\n"
    claude.write_text(original)

    result = run_cli(
        tmp_path, "init", str(project), "--client", "claude", check=False
    )
    assert result.returncode == 2
    assert "managed block markers are malformed" in result.stderr
    assert claude.read_text() == original
    assert not list(project.glob("CLAUDE.md.backup-*"))


def test_init_write_error_preserves_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "CLAUDE.md"
    original = "# Existing guidance\n"
    target.write_text(original)

    def fail_write(path: Path, text: str) -> None:
        raise PermissionError(f"not writable: {path}")

    monkeypatch.setattr(configuration, "atomic_text", fail_write)
    with pytest.raises(PermissionError, match="not writable"):
        configuration.init_project(tmp_path, ["claude"])
    assert target.read_text() == original
