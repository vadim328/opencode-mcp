from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from opencode_mcp.configuration import SERVER_NAME


COMMAND = os.environ.get("OPENCODE_MCP_TEST_COMMAND", "opencode-mcp")


def run_cli(home: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home)}
    return subprocess.run(
        [COMMAND, *args], text=True, capture_output=True, env=env, check=check
    )


def test_help_version_generic(tmp_path: Path) -> None:
    assert "serve" in run_cli(tmp_path, "--help").stdout
    assert "2.0.0" in run_cli(tmp_path, "--version").stdout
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
