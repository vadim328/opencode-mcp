from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ListRootsResult, Root

from opencode_mcp.bridge import (
    Bridge,
    MAX_OUTPUT,
    canonical_project_root,
    root_from_reference,
)


COMMAND = os.environ.get("OPENCODE_MCP_TEST_COMMAND", "opencode-mcp")


def payload(result):
    if result.structuredContent:
        return result.structuredContent.get("result", result.structuredContent)
    return json.loads(result.content[0].text)


async def wait_status(session, task_id, wanted, timeout=10):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        result = await session.call_tool("task_status", {"task_id": task_id})
        data = payload(result)
        if data["status"] in wanted:
            return data
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} did not reach {wanted}")


@pytest.mark.asyncio
async def test_handshake_lock_cancel_timeout_path_and_output(tmp_path: Path) -> None:
    root = tmp_path / "real-project"
    root.mkdir()
    (root / "marker.txt").write_text("unchanged\n")
    (root / "escape").symlink_to(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    assert canonical_project_root(str(alias)) == root.resolve()
    assert root_from_reference(str(alias)) == root.resolve()
    assert root_from_reference(alias.as_uri()) == root.resolve()
    with pytest.raises(ValueError):
        canonical_project_root("/")
    with pytest.raises(ValueError):
        root_from_reference("relative/path")

    fake = tmp_path / "fake-opencode"
    fake.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  *BIG*) exec python3 -c 'print(\"x\" * 250000)' ;;\n"
        "  *) exec sleep 30 ;;\n"
        "esac\n"
    )
    fake.chmod(0o700)
    state = tmp_path / "state"
    env = {
        **os.environ,
        "OPENCODE_BIN": str(fake),
        "OPENCODE_MCP_STATE_HOME": str(state),
        "PYTHONUNBUFFERED": "1",
    }
    params = StdioServerParameters(
        command=COMMAND,
        args=["serve", "--project-root", str(alias)],
        env=env,
    )
    async with AsyncExitStack() as stack:
        read1, write1 = await stack.enter_async_context(stdio_client(params))
        session1 = await stack.enter_async_context(ClientSession(read1, write1))
        await session1.initialize()
        read2, write2 = await stack.enter_async_context(stdio_client(params))
        session2 = await stack.enter_async_context(ClientSession(read2, write2))
        await session2.initialize()

        tools = await session1.list_tools()
        assert {tool.name for tool in tools.tools} == {
            "run_task",
            "task_status",
            "inspect_changes",
            "cancel_task",
        }
        run_schema = next(tool for tool in tools.tools if tool.name == "run_task")
        assert run_schema.inputSchema["properties"]["paths"]["anyOf"][0] == {
            "items": {"type": "string"},
            "type": "array",
        }
        inspect = payload(await session1.call_tool("inspect_changes", {}))
        assert inspect["project_root"] == str(root.resolve())
        assert Path(inspect["state_directory"]).is_relative_to(state)
        traversal = await session1.call_tool(
            "inspect_changes", {"paths": ["escape/outside.txt"]}
        )
        assert traversal.isError

        started = payload(
            await session1.call_tool(
                "run_task", {"prompt": "SLOW cancellation", "timeout_seconds": 30}
            )
        )
        await wait_status(session1, started["task_id"], {"running"})
        blocked = await session2.call_tool(
            "run_task", {"prompt": "blocked", "timeout_seconds": 30}
        )
        assert blocked.isError
        await session1.call_tool("cancel_task", {"task_id": started["task_id"]})
        await wait_status(session1, started["task_id"], {"cancelled"})

        timed = payload(
            await session1.call_tool(
                "run_task", {"prompt": "SLOW timeout", "timeout_seconds": 1}
            )
        )
        status = await wait_status(session1, timed["task_id"], {"timed_out"})
        assert "exceeded 1s" in status["error"]

        big = payload(
            await session1.call_tool(
                "run_task", {"prompt": "BIG output", "timeout_seconds": 30}
            )
        )
        status = await wait_status(session1, big["task_id"], {"succeeded"})
        assert len(status["output_tail"]) == MAX_OUTPUT

    assert (root / "marker.txt").read_text() == "unchanged\n"
    assert not (root / ".opencode").exists()
    assert all(
        path.stat().st_mode & 0o077 == 0
        for path in state.glob("projects/*/tasks/*.json")
    )


@pytest.mark.asyncio
async def test_paths_are_validated_and_mapped_to_opencode_file_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "app.py").write_text("pass\n")
    (root / "tests" / "test_app.py").write_text("def test_app(): pass\n")
    (root / "linked.py").symlink_to(root / "src" / "app.py")
    capture = tmp_path / "argv.json"
    fake = tmp_path / "opencode"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['CAPTURE'], 'w') as stream:\n"
        "    json.dump(sys.argv[1:], stream)\n"
    )
    fake.chmod(0o700)
    monkeypatch.setenv("CAPTURE", str(capture))
    monkeypatch.setenv("OPENCODE_MCP_STATE_HOME", str(tmp_path / "state"))
    bridge = Bridge(root, fake)

    with pytest.raises(ValueError, match="project-relative"):
        bridge._validate_paths([str(root / "src" / "app.py")])
    with pytest.raises(ValueError, match="escapes project root"):
        bridge._validate_paths(["../outside.py"])
    with pytest.raises(ValueError, match="must not traverse a symlink"):
        bridge._validate_paths(["linked.py"])

    started = await bridge.run_task(
        "Update the app",
        paths=["src/./app.py", "tests/test_app.py"],
    )
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        status = await bridge.task_status(started["task_id"])
        if status["status"] in {"succeeded", "failed"}:
            break
        await asyncio.sleep(0.05)
    assert status["status"] == "succeeded"
    assert status["paths"] == ["src/app.py", "tests/test_app.py"]

    argv = json.loads(capture.read_text())
    assert "--attach" not in argv
    assert [
        argv[index + 1] for index, value in enumerate(argv) if value == "--file"
    ] == ["src/app.py", "tests/test_app.py"]


def test_crash_releases_fcntl_lock(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    fake = tmp_path / "opencode"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o700)
    state = tmp_path / "state"
    code = (
        "import time;"
        "from pathlib import Path;"
        "from opencode_mcp.bridge import Bridge;"
        f"b=Bridge(Path({str(root)!r}),Path({str(fake)!r}));"
        "b._acquire_worker('a'*32);print('locked',flush=True);time.sleep(30)"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "OPENCODE_MCP_STATE_HOME": str(state)},
    )
    assert child.stdout and child.stdout.readline().strip() == "locked"
    child.kill()
    child.wait(timeout=5)
    old = os.environ.get("OPENCODE_MCP_STATE_HOME")
    os.environ["OPENCODE_MCP_STATE_HOME"] = str(state)
    try:
        bridge = Bridge(root, fake)
        bridge._acquire_worker("b" * 32)
        bridge._release_worker("b" * 32)
    finally:
        if old is None:
            os.environ.pop("OPENCODE_MCP_STATE_HOME", None)
        else:
            os.environ["OPENCODE_MCP_STATE_HOME"] = old


@pytest.mark.asyncio
async def test_session_root_is_resolved_from_mcp_roots(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    fake = tmp_path / "opencode"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o700)

    async def list_roots(_context):
        return ListRootsResult(roots=[Root(uri=root.as_uri(), name="workspace")])

    params = StdioServerParameters(
        command=COMMAND,
        args=["serve"],
        env={
            **os.environ,
            "OPENCODE_BIN": str(fake),
            "OPENCODE_MCP_STATE_HOME": str(tmp_path / "state"),
            "PYTHONUNBUFFERED": "1",
        },
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(
            read, write, list_roots_callback=list_roots
        ) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} == {
                "run_task",
                "task_status",
                "inspect_changes",
                "cancel_task",
            }
            inspected = payload(await session.call_tool("inspect_changes", {}))
            assert inspected["project_root"] == str(root.resolve())
