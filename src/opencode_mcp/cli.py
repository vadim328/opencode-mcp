"""Unified administrative and stdio command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__
from .bridge import serve
from .configuration import (
    DEFAULT_ENDPOINT,
    DEFAULT_MODEL,
    SERVER_NAME,
    client_detected,
    codex_path,
    cursor_path,
    executable,
    init_project,
    opencode_version,
    remove_codex,
    remove_json_server,
    server_entry,
    setup_codex,
    setup_json_client,
    setup_opencode,
    setup_policy,
)


def _add_scope(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--global", dest="global_scope", action="store_true")
    group.add_argument("--project", type=Path, metavar="PATH")
    parser.add_argument("--dry-run", action="store_true")
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument("--with-policy", action="store_true")
    policy.add_argument("--no-policy", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="opencode-mcp",
        description="Install, configure, diagnose, and serve the OpenCode MCP bridge.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve_parser = sub.add_parser("serve", help="run the stdio MCP server")
    serve_parser.add_argument("--project-root", metavar="PATH")

    init = sub.add_parser(
        "init",
        help="add OpenCode delegation policies to a project (no MCP config)",
        description=(
            "Add managed OpenCode delegation policies to a project. "
            "Default: all. This writes Cursor, Claude, and Codex "
            "policy files but does not write MCP or OpenCode configuration."
        ),
    )
    init.add_argument("path", nargs="?", type=Path, default=Path("."), metavar="PATH")
    init.add_argument(
        "--client",
        action="append",
        default=[],
        metavar="CLIENT",
        help=(
            "cursor, claude, codex, or all (default: all); repeat the option or "
            "use comma-separated values"
        ),
    )
    init.add_argument("--dry-run", action="store_true", help="show changes only")

    setup = sub.add_parser("setup", help="configure MCP clients or OpenCode")
    setup_sub = setup.add_subparsers(dest="client", required=True)
    for client in ("cursor", "claude", "codex"):
        child = setup_sub.add_parser(client)
        _add_scope(child)
    all_parser = setup_sub.add_parser("all")
    _add_scope(all_parser)
    all_parser.add_argument("--model", default=DEFAULT_MODEL)
    all_parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    generic_setup = setup_sub.add_parser("generic")
    generic_setup.add_argument("--json", action="store_true")
    open_parser = setup_sub.add_parser("opencode")
    open_parser.add_argument("--model", default=DEFAULT_MODEL)
    open_parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    open_parser.add_argument("--dry-run", action="store_true")

    config = sub.add_parser("config", help="print portable client configuration")
    config_sub = config.add_subparsers(dest="config_kind", required=True)
    generic_config = config_sub.add_parser("generic")
    generic_config.add_argument("--json", action="store_true")

    doctor = sub.add_parser("doctor", help="run installation diagnostics")
    doctor.add_argument(
        "--client", choices=["cursor", "claude", "codex", "all"], default="all"
    )
    doctor.add_argument("--project-root", type=Path)
    doctor.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    doctor.add_argument("--model", default=DEFAULT_MODEL)
    doctor.add_argument("--json", action="store_true")

    status = sub.add_parser("status", help="show package and client status")
    status.add_argument("--json", action="store_true")

    for name in ("remove", "uninstall-config"):
        remove = sub.add_parser(name, help="remove only the managed MCP entry")
        remove.add_argument("client", choices=["cursor", "claude", "codex"])
        group = remove.add_mutually_exclusive_group()
        group.add_argument("--global", dest="global_scope", action="store_true")
        group.add_argument("--project", type=Path, metavar="PATH")
        remove.add_argument("--yes", action="store_true")
        remove.add_argument("--dry-run", action="store_true")

    return parser


def _project(value: Path | None) -> Path | None:
    if value is None:
        return None
    root = value.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"project is not a directory: {root}")
    return root


def _print_results(results: list[dict[str, Any]], dry_run: bool = False) -> None:
    for item in results:
        path = item.get("path", "(not applicable)")
        if item.get("skipped"):
            print(f"SKIP {path}: {item['reason']}")
        elif item.get("changed"):
            if "existed" in item:
                action = "UPDATE" if item["existed"] else "CREATE"
                prefix = f"WOULD {action}" if dry_run else f"{action}D"
            else:
                prefix = "WOULD CHANGE" if dry_run else "CHANGED"
            print(f"{prefix} {path}")
            if item.get("backup"):
                print(f"  backup: {item['backup']}")
            if item.get("reload_required"):
                print("  reload required: yes")
        else:
            print(f"UNCHANGED {path}")


def _init_clients(values: list[str]) -> list[str]:
    requested = [
        item.strip().lower()
        for value in values
        for item in value.split(",")
        if item.strip()
    ] or ["all"]
    allowed = {"cursor", "claude", "codex", "all"}
    invalid = sorted(set(requested) - allowed)
    if invalid:
        raise ValueError(
            f"invalid init client(s): {', '.join(invalid)}; "
            "choose cursor, claude, codex, or all"
        )
    if "all" in requested:
        return ["cursor", "claude", "codex"]
    return [client for client in ("cursor", "claude", "codex") if client in requested]


def _init(args: argparse.Namespace) -> int:
    project = _project(args.path)
    assert project is not None
    clients = _init_clients(args.client)
    results = init_project(project, clients, args.dry_run)
    _print_results(results, args.dry_run)
    print("Policies only: global MCP and OpenCode configuration were not changed.")
    return 0


def _generic(as_json: bool) -> int:
    entry = server_entry("generic")
    payload = {
        "mcpServers": {SERVER_NAME: entry},
        "workspaceRoot": {
            "strategy": "Server uses CLAUDE_PROJECT_DIR when provided, otherwise cwd.",
            "explicit": ["serve", "--project-root", "/absolute/workspace/path"],
        },
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps({"mcpServers": payload["mcpServers"]}, indent=2))
        print(
            "\nWorkspace root: launch the client from the workspace, set "
            "CLAUDE_PROJECT_DIR, or append --project-root /absolute/path."
        )
    return 0


def _setup(args: argparse.Namespace) -> int:
    if args.client == "generic":
        return _generic(args.json)
    if args.client == "opencode":
        results = setup_opencode(args.model, args.endpoint, args.dry_run)
        _print_results(results, args.dry_run)
        return 0

    project = _project(args.project)
    clients = ["cursor", "claude", "codex"] if args.client == "all" else [args.client]
    results: list[dict[str, Any]] = []
    for client in clients:
        if client == "codex":
            results.append(setup_codex(project, args.dry_run))
        else:
            results.append(setup_json_client(client, project, args.dry_run))
        if args.with_policy:
            results.append(setup_policy(client, project, args.dry_run))
    if args.client == "all":
        results.extend(setup_opencode(args.model, args.endpoint, args.dry_run))
    _print_results(results, args.dry_run)
    if args.client in {"cursor", "all"} and any(
        result.get("reload_required") for result in results
    ):
        print("Cursor: reload the window to activate the MCP server.")
    return 0


def _remove(args: argparse.Namespace) -> int:
    project = _project(args.project)
    if not args.yes and not args.dry_run:
        answer = input(
            f"Remove only '{SERVER_NAME}' from {args.client} "
            f"{'project' if project else 'global'} config? [y/N] "
        )
        if answer.lower() not in {"y", "yes"}:
            print("Cancelled.")
            return 1
    if args.client == "codex":
        result = remove_codex(project, args.dry_run)
    else:
        path = (
            cursor_path(project)
            if args.client == "cursor"
            else (project / ".mcp.json" if project else Path.home() / ".claude.json")
        )
        result = remove_json_server(path, args.dry_run)
    _print_results([result], args.dry_run)
    return 0


def _lmstudio(endpoint: str, model: str) -> dict[str, Any]:
    url = endpoint.rstrip("/") + "/models"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            data = json.load(response)
        ids = [item.get("id") for item in data.get("data", [])]
        wanted = model.split("/", 1)[-1]
        return {"ok": wanted in ids, "url": url, "model": wanted, "models": ids}
    except (OSError, urllib.error.URLError, ValueError) as exc:
        return {"ok": False, "url": url, "error": str(exc)}


async def _handshake(root: Path) -> dict[str, Any]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=executable(),
        args=["serve", "--project-root", str(root)],
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
        names = sorted(tool.name for tool in tools.tools)
        expected = ["cancel_task", "inspect_changes", "run_task", "task_status"]
        return {"ok": names == expected, "tools": names}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _doctor(args: argparse.Namespace) -> int:
    root = _project(args.project_root) or Path.cwd().resolve()
    checks: dict[str, Any] = {
        "package": {
            "ok": True,
            "version": importlib.metadata.version("opencode-mcp"),
            "command": executable(),
        },
        "opencode": opencode_version(),
        "lmstudio": _lmstudio(args.endpoint, args.model),
        "agent": {
            "ok": (
                Path.home()
                / ".config"
                / "opencode"
                / "agents"
                / "routine-worker.md"
            ).exists()
        },
        "handshake": asyncio.run(_handshake(root)),
    }
    clients = (
        ["cursor", "claude", "codex"]
        if args.client == "all"
        else [args.client]
    )
    checks["clients"] = [client_detected(client) for client in clients]
    ok = all(
        item.get("ok", item.get("configured", False))
        for key, value in checks.items()
        for item in (value if isinstance(value, list) else [value])
        if key != "clients" or item.get("configured")
    )
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        for name, value in checks.items():
            if isinstance(value, list):
                for item in value:
                    state = "OK" if item["configured"] else "NOT CONFIGURED"
                    print(f"{state:14} {item['client']}: {item['path']}")
            else:
                state = "OK" if value.get("ok") else "FAIL"
                detail = value.get("version") or value.get("error") or ""
                print(f"{state:14} {name}: {detail}")
    return 0 if checks["package"]["ok"] and checks["handshake"]["ok"] else 1


def _status(as_json: bool) -> int:
    data = {
        "package": {
            "version": __version__,
            "command": executable(),
            "source": str(Path(__file__).resolve().parents[2]),
        },
        "opencode": opencode_version(),
        "clients": [
            client_detected("cursor"),
            client_detected("claude"),
            client_detected("codex"),
        ],
    }
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        print(f"opencode-mcp {data['package']['version']}: {data['package']['command']}")
        open_state = "available" if data["opencode"].get("ok") else "unavailable"
        print(f"OpenCode: {open_state} ({data['opencode'].get('path')})")
        for item in data["clients"]:
            print(
                f"{item['client']}: "
                f"{'configured' if item['configured'] else 'not configured'} "
                f"({item['path']})"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # Backward compatibility: old launcher accepted options without "serve".
    if raw and raw[0].startswith("-") and raw[0] not in {"--help", "-h", "--version"}:
        raw.insert(0, "serve")
    parser = build_parser()
    args = parser.parse_args(raw)
    try:
        if args.command == "serve":
            return serve(args.project_root)
        if args.command == "init":
            return _init(args)
        if args.command == "setup":
            return _setup(args)
        if args.command == "config":
            return _generic(args.json)
        if args.command == "doctor":
            return _doctor(args)
        if args.command == "status":
            return _status(args.json)
        if args.command in {"remove", "uninstall-config"}:
            return _remove(args)
        parser.print_help()
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"opencode-mcp: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
