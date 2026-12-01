"""Safe client configuration adapters."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 only
    import tomli as tomllib

SERVER_NAME = "opencode-worker"
POLICY_BEGIN = "<!-- BEGIN opencode-mcp managed policy -->"
POLICY_END = "<!-- END opencode-mcp managed policy -->"
CODEX_BEGIN = "# BEGIN opencode-mcp managed server"
CODEX_END = "# END opencode-mcp managed server"
CURSOR_BEGIN = "<!-- BEGIN opencode-mcp managed cursor policy -->"
CURSOR_END = "<!-- END opencode-mcp managed cursor policy -->"
DEFAULT_ENDPOINT = "http://127.0.0.1:1234/v1"
DEFAULT_MODEL = "lmstudio/qwen3-coder-30b-a3b-instruct"

POLICY_TEXT = """OpenCode delegation policy:

- The client remains the orchestrator and is responsible for scope, safety, review,
  and the final answer.
- Delegate only bounded routine coding tasks suitable for the local worker.
- When relevant project-relative files are known, always pass them through
  `run_task.paths`; keep paths narrow and relevant, excluding the whole project,
  secrets, generated output, and vendor files.
- If paths are unknown, first find the relevant files locally or delegate narrow
  read-only discovery; never send a vague whole-project task.
- Instruct the worker to inspect, edit, and test through tool calls first, then
  provide detailed explanation and its final report after changes are complete,
  so it does not exhaust the output limit before its first tool call.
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

CURSOR_POLICY_TEXT = f"""---
description: Safely orchestrate bounded routine work through OpenCode MCP
alwaysApply: true
---

{CURSOR_BEGIN}
{POLICY_TEXT.rstrip()}
{CURSOR_END}
"""

AGENT_TEXT = """---
description: Implements one scoped routine task, verifies it, and reports results
mode: all
model: {model}
steps: 40
permissions:
  - action: external_directory
    resource: "*"
    effect: deny
  - action: subagent
    resource: "*"
    effect: deny
  - action: read
    resource: "*.env*"
    effect: deny
  - action: read
    resource: "**/.env*"
    effect: deny
  - action: shell
    resource: "git push *"
    effect: deny
  - action: shell
    resource: "git commit *"
    effect: deny
  - action: shell
    resource: "git add *"
    effect: deny
  - action: shell
    resource: "git reset *"
    effect: deny
  - action: shell
    resource: "git clean *"
    effect: deny
  - action: shell
    resource: "git checkout *"
    effect: deny
  - action: shell
    resource: "git restore *"
    effect: deny
  - action: shell
    resource: "git switch *"
    effect: deny
  - action: shell
    resource: "rm *"
    effect: deny
  - action: shell
    resource: "sudo *"
    effect: deny
  - action: shell
    resource: "ssh *"
    effect: deny
---

You are a subordinate implementation worker. Complete only the delegated task and
preserve unrelated user work. Never commit, push, deploy, publish, read secrets,
alter credentials, or use destructive commands. Run relevant focused tests.

Finish with exactly: SUMMARY, FILES CHANGED, TESTS, RISKS/FOLLOW-UPS.
"""


def executable() -> str:
    user_launcher = Path.home() / ".local" / "bin" / "opencode-mcp"
    if user_launcher.exists():
        return str(user_launcher)
    discovered = shutil.which("opencode-mcp")
    invoked = Path(sys.argv[0]).expanduser()
    if discovered:
        return str(Path(discovered).resolve())
    if invoked.name == "opencode-mcp" and invoked.exists():
        return str(invoked.resolve())
    sibling = Path(sys.executable).with_name("opencode-mcp")
    if sibling.exists():
        return str(sibling.resolve())
    return str(user_launcher)


def server_entry(client: str, project: Path | None = None) -> dict[str, Any]:
    args = ["serve"]
    if project:
        args += ["--project-root", str(project)]
    entry: dict[str, Any] = {
        "type": "stdio",
        "command": executable(),
        "args": args,
    }
    if client == "cursor":
        entry["env"] = {"PYTHONUNBUFFERED": "1"}
    return entry


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    target = path.with_name(f"{path.name}.backup-{_stamp()}")
    suffix = 1
    while target.exists():
        target = path.with_name(f"{path.name}.backup-{_stamp()}-{suffix}")
        suffix += 1
    shutil.copy2(path, target)
    return target


def atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"refusing to modify malformed JSON {path}: line {exc.lineno}, "
            f"column {exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"refusing to modify {path}: top-level JSON must be an object")
    return data


def merge_json_server(
    path: Path, entry: dict[str, Any], dry_run: bool = False
) -> dict[str, Any]:
    data = load_json(path)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"refusing to modify {path}: mcpServers must be an object")
    changed = servers.get(SERVER_NAME) != entry
    result: dict[str, Any] = {
        "path": str(path),
        "changed": changed,
        "backup": None,
        "reload_required": changed,
    }
    if changed and not dry_run:
        saved = backup(path)
        servers[SERVER_NAME] = entry
        atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        result["backup"] = str(saved) if saved else None
    return result


def remove_json_server(path: Path, dry_run: bool = False) -> dict[str, Any]:
    data = load_json(path)
    servers = data.get("mcpServers", {})
    changed = isinstance(servers, dict) and SERVER_NAME in servers
    result: dict[str, Any] = {
        "path": str(path),
        "changed": changed,
        "backup": None,
        "reload_required": changed,
    }
    if changed and not dry_run:
        saved = backup(path)
        del servers[SERVER_NAME]
        atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        result["backup"] = str(saved) if saved else None
    return result


def cursor_path(project: Path | None) -> Path:
    return (
        project / ".cursor" / "mcp.json"
        if project
        else Path.home() / ".cursor" / "mcp.json"
    )


def claude_path(project: Path | None) -> Path:
    return project / ".mcp.json" if project else Path.home() / ".claude.json"


def codex_path(project: Path | None) -> Path:
    return (
        project / ".codex" / "config.toml"
        if project
        else Path.home() / ".codex" / "config.toml"
    )


def setup_json_client(
    client: str, project: Path | None, dry_run: bool
) -> dict[str, Any]:
    if client == "cursor":
        path = cursor_path(project)
    elif client == "claude":
        path = claude_path(project)
    else:
        raise ValueError(f"unsupported JSON client: {client}")
    return merge_json_server(path, server_entry(client, project), dry_run)


def _codex_block(project: Path | None) -> str:
    args = ["serve"]
    if project:
        args += ["--project-root", str(project)]
    args_text = ", ".join(json.dumps(item) for item in args)
    return (
        f"{CODEX_BEGIN}\n"
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {json.dumps(executable())}\n"
        f"args = [{args_text}]\n"
        f"{CODEX_END}"
    )


def _replace_marked(text: str, begin: str, end: str, block: str | None) -> str:
    start = text.find(begin)
    finish = text.find(end)
    if (start < 0) != (finish < 0) or (start >= 0 and finish < start):
        raise ValueError(f"managed block markers are malformed: {begin}")
    if start >= 0:
        finish += len(end)
        replacement = block or ""
        return (text[:start] + replacement + text[finish:]).strip() + "\n"
    if block is None:
        return text
    return text.rstrip() + ("\n\n" if text.strip() else "") + block + "\n"


def setup_codex(project: Path | None, dry_run: bool) -> dict[str, Any]:
    path = codex_path(project)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"refusing to modify malformed TOML {path}: {exc}") from exc
    block = _codex_block(project)
    updated = _replace_marked(text, CODEX_BEGIN, CODEX_END, block)
    tomllib.loads(updated)
    changed = updated != text
    result: dict[str, Any] = {
        "path": str(path),
        "changed": changed,
        "backup": None,
        "reload_required": changed,
        "method": "documented config.toml managed block",
    }
    if changed and not dry_run:
        saved = backup(path)
        atomic_text(path, updated)
        result["backup"] = str(saved) if saved else None
    return result


def remove_codex(project: Path | None, dry_run: bool) -> dict[str, Any]:
    path = codex_path(project)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"refusing to modify malformed TOML {path}: {exc}") from exc
    updated = _replace_marked(text, CODEX_BEGIN, CODEX_END, None)
    changed = updated != text
    result: dict[str, Any] = {
        "path": str(path),
        "changed": changed,
        "backup": None,
        "reload_required": changed,
    }
    if changed and not dry_run:
        saved = backup(path)
        atomic_text(path, updated)
        result["backup"] = str(saved) if saved else None
    return result


def merge_policy(path: Path, dry_run: bool) -> dict[str, Any]:
    existed = path.exists()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f"{POLICY_BEGIN}\n{POLICY_TEXT.rstrip()}\n{POLICY_END}"
    updated = _replace_marked(text, POLICY_BEGIN, POLICY_END, block)
    changed = updated != text
    result: dict[str, Any] = {
        "path": str(path),
        "changed": changed,
        "backup": None,
        "existed": existed,
    }
    if changed and not dry_run:
        saved = backup(path)
        atomic_text(path, updated)
        result["backup"] = str(saved) if saved else None
    return result


def _is_always_apply_cursor_rule(text: str) -> bool:
    if not text.startswith("---"):
        return False
    finish = text.find("\n---", 3)
    if finish < 0:
        return False
    frontmatter = text[3:finish]
    return any(
        line.strip().lower().replace(" ", "") == "alwaysapply:true"
        for line in frontmatter.splitlines()
    )


def _is_known_cursor_policy(text: str) -> bool:
    if CURSOR_BEGIN in text or POLICY_BEGIN in text:
        return True
    lowered = text.lower()
    return (
        "opencode" in lowered
        and "run_task" in text
        and "task_status" in text
        and "inspect_changes" in text
    )


def setup_cursor_policy(project: Path, dry_run: bool) -> dict[str, Any]:
    rules = project / ".cursor" / "rules"
    managed = rules / "opencode-orchestrator.mdc"
    legacy = rules / "orchestrator.mdc"

    path = managed
    if legacy.exists() and not managed.exists():
        legacy_text = legacy.read_text(encoding="utf-8")
        if _is_known_cursor_policy(legacy_text):
            path = legacy
        elif _is_always_apply_cursor_rule(legacy_text):
            raise ValueError(
                f"refusing to create a second alwaysApply orchestrator rule; "
                f"review existing {legacy}"
            )

    existed = path.exists()
    old = path.read_text(encoding="utf-8") if existed else ""
    if existed and not _is_known_cursor_policy(old):
        raise ValueError(f"refusing to overwrite unmanaged Cursor rule {path}")
    if CURSOR_BEGIN in old:
        block = f"{CURSOR_BEGIN}\n{POLICY_TEXT.rstrip()}\n{CURSOR_END}"
        updated = _replace_marked(old, CURSOR_BEGIN, CURSOR_END, block)
    else:
        updated = CURSOR_POLICY_TEXT
    changed = old != updated
    result: dict[str, Any] = {
        "path": str(path),
        "changed": changed,
        "backup": None,
        "existed": existed,
    }
    if changed and not dry_run:
        saved = backup(path)
        atomic_text(path, updated)
        result["backup"] = str(saved) if saved else None
    return result


def init_project(
    project: Path, clients: list[str], dry_run: bool = False
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for client in clients:
        if client == "cursor":
            results.append(setup_cursor_policy(project, dry_run))
        elif client == "claude":
            results.append(merge_policy(project / "CLAUDE.md", dry_run))
        elif client == "codex":
            results.append(merge_policy(project / "AGENTS.md", dry_run))
        else:
            raise ValueError(f"unsupported init client: {client}")
    return results


def setup_policy(client: str, project: Path | None, dry_run: bool) -> dict[str, Any]:
    if client == "cursor":
        if project is not None:
            return setup_cursor_policy(project, dry_run)
        return {
            "changed": False,
            "skipped": True,
            "reason": "Cursor global User Rules are UI-managed; use project mode.",
        }
    if client == "claude":
        path = (
            project / "CLAUDE.md"
            if project
            else Path.home() / ".claude" / "CLAUDE.md"
        )
    elif client == "codex":
        if project is None:
            return {
                "changed": False,
                "skipped": True,
                "reason": "No reliable documented global AGENTS.md location; use project mode.",
            }
        path = project / "AGENTS.md"
    return merge_policy(path, dry_run)


def setup_opencode(
    model: str = DEFAULT_MODEL,
    endpoint: str = DEFAULT_ENDPOINT,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    config_path = Path.home() / ".config" / "opencode" / "opencode.json"
    data = load_json(config_path)
    desired = json.loads(json.dumps(data))
    providers = desired.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise ValueError(f"refusing to modify {config_path}: providers must be an object")
    provider = providers.setdefault("lmstudio", {})
    if not isinstance(provider, dict):
        raise ValueError(f"refusing to modify {config_path}: lmstudio must be an object")
    settings = provider.setdefault("settings", {})
    if not isinstance(settings, dict):
        raise ValueError(f"refusing to modify {config_path}: settings must be an object")
    settings["baseURL"] = endpoint
    desired["model"] = model
    desired["default_agent"] = "routine-worker"
    changed = desired != data
    config_result: dict[str, Any] = {
        "path": str(config_path),
        "changed": changed,
        "backup": None,
    }
    if changed and not dry_run:
        saved = backup(config_path)
        atomic_text(
            config_path, json.dumps(desired, ensure_ascii=False, indent=2) + "\n"
        )
        config_result["backup"] = str(saved) if saved else None

    agent_path = Path.home() / ".config" / "opencode" / "agents" / "routine-worker.md"
    agent_text = AGENT_TEXT.format(model=model)
    old_agent = agent_path.read_text(encoding="utf-8") if agent_path.exists() else ""
    agent_changed = old_agent != agent_text
    agent_result: dict[str, Any] = {
        "path": str(agent_path),
        "changed": agent_changed,
        "backup": None,
    }
    if agent_changed and not dry_run:
        saved = backup(agent_path)
        atomic_text(agent_path, agent_text)
        agent_result["backup"] = str(saved) if saved else None
    return [config_result, agent_result]


def client_detected(client: str, project: Path | None = None) -> dict[str, Any]:
    if client in {"cursor", "claude"}:
        path = cursor_path(project) if client == "cursor" else claude_path(project)
        try:
            data = load_json(path)
            configured = SERVER_NAME in data.get("mcpServers", {})
            error = None
        except ValueError as exc:
            configured = False
            error = str(exc)
    else:
        path = codex_path(project)
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        configured = CODEX_BEGIN in text and CODEX_END in text
        error = None
    return {
        "client": client,
        "cli": shutil.which(client),
        "path": str(path),
        "configured": configured,
        "error": error,
    }


def opencode_version() -> dict[str, Any]:
    binary = shutil.which("opencode") or "/opt/homebrew/bin/opencode"
    try:
        completed = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        output = (completed.stdout + completed.stderr).strip()
        return {
            "ok": completed.returncode == 0,
            "path": binary,
            "version": output,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "path": binary, "error": str(exc)}
