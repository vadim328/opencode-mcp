"""Production stdio MCP bridge and persistent task state."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel

warnings.filterwarnings(
    "ignore", message=r"Field 'lifespan' has an incomplete definition:.*"
)
from mcp import types
from mcp.server.fastmcp import Context, FastMCP

DEFAULT_MODEL = "lmstudio/qwen3-coder-30b-a3b-instruct"
DEFAULT_AGENT = "routine-worker"
MAX_OUTPUT = 200_000
FINAL_STATES = {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}


def canonical_project_root(raw: str) -> Path:
    if not raw or not raw.strip():
        raise ValueError("project root must not be empty")
    root = Path(raw).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"project root is not a directory: {root}")
    if root == Path(root.anchor):
        raise ValueError("project root must not be a filesystem root")
    return root


def resolve_project_root(explicit: str | None = None) -> Path:
    """Resolve an explicitly configured root, or a safe cwd fallback."""
    raw = explicit or next(
        (
            value
            for name in (
                "OPENCODE_MCP_PROJECT_ROOT",
                "CLAUDE_PROJECT_DIR",
                "PROJECT_ROOT",
            )
            if (value := os.environ.get(name))
        ),
        None,
    )
    if raw:
        return canonical_project_root(raw)
    cwd = canonical_project_root(os.getcwd())
    if cwd == Path.home().resolve():
        raise ValueError(
            "no workspace root was supplied; refusing to use the home directory"
        )
    try:
        probe = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        probe = None
    if probe is not None and probe.returncode == 0 and probe.stdout.strip():
        return canonical_project_root(probe.stdout.strip())
    return cwd


def configured_project_root(explicit: str | None = None) -> Path | None:
    """Return only roots intentionally supplied before the MCP session starts."""
    raw = explicit or next(
        (
            value
            for name in (
                "OPENCODE_MCP_PROJECT_ROOT",
                "CLAUDE_PROJECT_DIR",
                "PROJECT_ROOT",
            )
            if (value := os.environ.get(name))
        ),
        None,
    )
    return canonical_project_root(raw) if raw else None


def root_from_uri(uri: str) -> Path:
    parsed = urlsplit(uri)
    if parsed.scheme != "file":
        raise ValueError(f"workspace root must use a file URI, got {parsed.scheme!r}")
    if parsed.netloc not in {"", "localhost"}:
        raise ValueError(f"remote workspace roots are unsupported: {uri}")
    return canonical_project_root(unquote(parsed.path))


def root_from_reference(value: str) -> Path:
    """Accept a standard file URI and Cursor's absolute-path roots response."""
    parsed = urlsplit(value)
    if parsed.scheme:
        return root_from_uri(value)
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"workspace root must be an absolute local path: {value!r}")
    return canonical_project_root(value)


class _ClientRoot(BaseModel):
    uri: str
    name: str | None = None


class _ClientRoots(BaseModel):
    roots: list[_ClientRoot]


def default_state_home() -> Path:
    override = os.environ.get("OPENCODE_MCP_STATE_HOME")
    if override:
        return Path(override).expanduser().resolve(strict=False)
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser().resolve(strict=False) / "opencode-mcp"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "opencode-mcp"
    return Path.home() / ".local" / "state" / "opencode-mcp"


def find_opencode() -> Path:
    configured = os.environ.get("OPENCODE_BIN")
    candidate = configured or shutil.which("opencode")
    if not candidate:
        fallback = Path("/opt/homebrew/bin/opencode")
        candidate = str(fallback) if fallback.exists() else ""
    if not candidate:
        raise RuntimeError("OpenCode executable was not found")
    executable = Path(candidate).expanduser().resolve(strict=True)
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise RuntimeError(f"OpenCode executable is unavailable: {executable}")
    return executable


class Bridge:
    def __init__(
        self,
        root: Path,
        opencode: Path,
        model: str | None = None,
        agent: str | None = None,
    ) -> None:
        self.root = root
        self.opencode = opencode
        self.model = model or os.environ.get("OPENCODE_MCP_MODEL", DEFAULT_MODEL)
        self.agent = agent or os.environ.get("OPENCODE_MCP_AGENT", DEFAULT_AGENT)
        project_hash = hashlib.sha256(os.fsencode(str(root))).hexdigest()[:24]
        self.state_dir = default_state_home() / "projects" / project_hash
        self.task_dir = self.state_dir / "tasks"
        self.lock_file = self.state_dir / "worker.lock"
        self._state_lock = threading.RLock()
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._worker_locks: dict[str, Any] = {}
        self._ensure_state_dirs()

    def _ensure_state_dirs(self) -> None:
        self.task_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for path in (
            self.state_dir.parent.parent,
            self.state_dir.parent,
            self.state_dir,
            self.task_dir,
        ):
            try:
                path.chmod(0o700)
            except OSError:
                pass
        metadata = self.state_dir / "project.json"
        if not metadata.exists():
            self._atomic_write(
                metadata, {"project_root": str(self.root), "created_at": time.time()}
            )

    def _inside_root(self, relative: str) -> Path:
        candidate = Path(relative)
        if candidate.is_absolute():
            raise ValueError(f"path must be project-relative: {relative!r}")
        current = self.root
        for part in candidate.parts:
            current /= part
            if current.is_symlink():
                raise ValueError(f"path must not traverse a symlink: {relative!r}")
        resolved = (self.root / candidate).resolve(strict=False)
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"path escapes project root: {relative!r}") from exc
        return resolved

    def _validate_paths(self, paths: list[str] | None) -> list[str]:
        return [
            self._inside_root(raw).relative_to(self.root).as_posix()
            for raw in paths or []
        ]

    def _task_file(self, task_id: str) -> Path:
        if len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
            raise ValueError("invalid task_id")
        return self.task_dir / f"{task_id}.json"

    def _read_task(self, task_id: str) -> dict[str, Any]:
        path = self._task_file(task_id)
        if not path.exists():
            raise ValueError(f"unknown task_id: {task_id}")
        with self._state_lock:
            return json.loads(path.read_text(encoding="utf-8"))

    def _atomic_write(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        with self._state_lock:
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, path)
                path.chmod(0o600)
            finally:
                temp.unlink(missing_ok=True)

    def _write_task(self, data: dict[str, Any]) -> None:
        self._atomic_write(self._task_file(data["task_id"]), data)

    @staticmethod
    def _pid_alive(pid: int | None) -> bool:
        if not pid:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    @classmethod
    def _terminate_group(cls, pid: int, grace: float = 3.0) -> None:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and cls._pid_alive(pid):
            time.sleep(0.05)
        if cls._pid_alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _lock_metadata(self) -> dict[str, Any]:
        try:
            return json.loads(self.lock_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _acquire_worker(self, task_id: str) -> None:
        fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        handle = os.fdopen(fd, "r+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.close()
            active = self._lock_metadata().get("task_id", "unknown")
            raise RuntimeError(f"another mutating worker is active: {active}") from exc
        os.set_inheritable(handle.fileno(), False)
        handle.seek(0)
        handle.truncate()
        json.dump(
            {"task_id": task_id, "server_pid": os.getpid(), "locked_at": time.time()},
            handle,
        )
        handle.flush()
        os.fsync(handle.fileno())
        self._worker_locks[task_id] = handle
        self._reconcile_orphans(exclude=task_id)

    def _release_worker(self, task_id: str) -> None:
        handle = self._worker_locks.pop(task_id, None)
        if handle is None:
            return
        try:
            handle.seek(0)
            handle.truncate()
            handle.flush()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def _reconcile_orphans(self, exclude: str | None = None) -> None:
        for path in self.task_dir.glob("*.json"):
            if exclude and path.stem == exclude:
                continue
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if task.get("status") not in {"queued", "running", "cancelling"}:
                continue
            if self._pid_alive(task.get("server_pid")):
                continue
            child_pid = task.get("pid")
            if self._pid_alive(child_pid):
                self._terminate_group(child_pid)
            task.update(
                status="interrupted",
                finished_at=time.time(),
                error="MCP server exited; orphaned worker was terminated",
            )
            self._write_task(task)

    def _run_git(
        self, args: list[str], paths: list[str] | None = None
    ) -> dict[str, Any]:
        command = ["git", "-C", str(self.root), *args]
        if paths:
            command.extend(["--", *paths])
        try:
            completed = subprocess.run(
                command, text=True, capture_output=True, timeout=15, check=False
            )
        except FileNotFoundError:
            return {"ok": False, "error": "git_not_installed", "output": ""}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "git_timeout", "output": ""}
        output = (completed.stdout + completed.stderr)[-MAX_OUTPUT:]
        return {
            "ok": completed.returncode == 0,
            "returncode": completed.returncode,
            "output": output,
        }

    def _snapshot(self, paths: list[str] | None = None) -> dict[str, Any]:
        probe = self._run_git(["rev-parse", "--is-inside-work-tree"])
        if not probe["ok"] or probe["output"].strip() != "true":
            return {"is_git_repository": False, "reason": "not_a_git_repository"}
        status = self._run_git(["status", "--short"], paths)
        unstaged = self._run_git(["diff", "--no-ext-diff"], paths)
        staged = self._run_git(["diff", "--cached", "--no-ext-diff"], paths)
        combined = status["output"] + "\0" + unstaged["output"] + "\0" + staged["output"]
        return {
            "is_git_repository": True,
            "status": status["output"],
            "diff": unstaged["output"],
            "staged_diff": staged["output"],
            "fingerprint": hashlib.sha256(combined.encode()).hexdigest(),
        }

    async def execute(
        self, task_id: str, prompt: str, timeout_seconds: int, paths: list[str]
    ) -> None:
        task = self._read_task(task_id)
        process: asyncio.subprocess.Process | None = None
        scoped = ", ".join(paths) if paths else "the project as needed"
        worker_prompt = f"""Complete this delegated task in {self.root}:

{prompt}

Scope hint: {scoped}.
Do not commit, push, deploy, access secrets, or perform destructive actions.
Preserve unrelated user changes. Run relevant tests. End with a structured report:
SUMMARY, FILES CHANGED, TESTS, RISKS/FOLLOW-UPS.
"""
        command = [
            str(self.opencode),
            "--standalone",
            "run",
            "--format",
            "json",
            "--agent",
            self.agent,
            "--model",
            self.model,
            "--archived",
            "--title",
            f"mcp-{task_id}",
        ]
        for path in paths:
            command.extend(["--file", path])
        command.append(worker_prompt)
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=self.root,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
            with self._state_lock:
                self._processes[task_id] = process
            task.update(
                status="running",
                started_at=time.time(),
                pid=process.pid,
                server_pid=os.getpid(),
                command=command[:-1],
            )
            self._write_task(task)
            try:
                stdout, _ = await asyncio.wait_for(
                    process.communicate(), timeout=timeout_seconds
                )
                output = (stdout or b"").decode("utf-8", errors="replace")[-MAX_OUTPUT:]
                persisted = self._read_task(task_id)
                if persisted.get("status") in {"cancelling", "cancelled"}:
                    task = persisted
                    task.update(status="cancelled", returncode=process.returncode)
                else:
                    task.update(
                        status="succeeded" if process.returncode == 0 else "failed",
                        returncode=process.returncode,
                    )
                task.update(finished_at=time.time(), output_tail=output)
            except asyncio.TimeoutError:
                await asyncio.to_thread(self._terminate_group, process.pid)
                stdout, _ = await process.communicate()
                output = (stdout or b"").decode("utf-8", errors="replace")[-MAX_OUTPUT:]
                task.update(
                    status="timed_out",
                    finished_at=time.time(),
                    error=f"exceeded {timeout_seconds}s timeout",
                    output_tail=output,
                )
        except asyncio.CancelledError:
            if process is not None and process.returncode is None:
                await asyncio.to_thread(self._terminate_group, process.pid)
                await process.communicate()
            task.update(
                status="interrupted",
                finished_at=time.time(),
                error="MCP server stopped while the worker was active",
            )
        except Exception as exc:
            task.update(
                status="failed",
                finished_at=time.time(),
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            with self._state_lock:
                self._processes.pop(task_id, None)
            self._write_task(task)
            self._release_worker(task_id)

    async def run_task(
        self,
        prompt: str,
        timeout_seconds: int = 1800,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        if not prompt.strip():
            raise ValueError("prompt must not be empty")
        if not 1 <= timeout_seconds <= 7200:
            raise ValueError("timeout_seconds must be between 1 and 7200")
        validated = self._validate_paths(paths)
        task_id = uuid.uuid4().hex
        self._acquire_worker(task_id)
        task = {
            "task_id": task_id,
            "status": "queued",
            "created_at": time.time(),
            "server_pid": os.getpid(),
            "timeout_seconds": timeout_seconds,
            "paths": validated,
            "baseline": self._snapshot(validated or None),
        }
        try:
            self._write_task(task)
            asyncio.create_task(
                self.execute(task_id, prompt.strip(), timeout_seconds, validated)
            )
        except Exception:
            self._release_worker(task_id)
            raise
        return {"task_id": task_id, "status": "queued", "baseline": task["baseline"]}

    async def task_status(self, task_id: str) -> dict[str, Any]:
        task = self._read_task(task_id)
        if (
            task.get("status") in {"queued", "running", "cancelling"}
            and not self._pid_alive(task.get("server_pid"))
        ):
            child_pid = task.get("pid")
            if self._pid_alive(child_pid):
                await asyncio.to_thread(self._terminate_group, child_pid)
            task.update(
                status="interrupted",
                finished_at=time.time(),
                error="MCP server exited; orphaned worker was terminated",
            )
            self._write_task(task)
        task["active"] = (
            task.get("status") in {"queued", "running", "cancelling"}
            and self._pid_alive(task.get("server_pid"))
        )
        return task

    async def inspect_changes(
        self, task_id: str | None = None, paths: list[str] | None = None
    ) -> dict[str, Any]:
        validated = self._validate_paths(paths)
        current = self._snapshot(validated or None)
        result: dict[str, Any] = {
            "project_root": str(self.root),
            "state_directory": str(self.state_dir),
            "paths": validated,
            "current": current,
        }
        if task_id:
            baseline = self._read_task(task_id).get("baseline")
            result.update(
                task_id=task_id,
                baseline=baseline,
                changed_since_baseline=(
                    bool(current.get("is_git_repository"))
                    and current.get("fingerprint") != (baseline or {}).get("fingerprint")
                ),
            )
        return result

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        task = self._read_task(task_id)
        if task.get("status") not in {"queued", "running", "cancelling"}:
            return {
                "task_id": task_id,
                "status": task.get("status"),
                "cancelled": False,
            }
        task.update(status="cancelling", cancel_requested_at=time.time())
        self._write_task(task)
        process = self._processes.get(task_id)
        pid = process.pid if process else task.get("pid")
        if pid and self._pid_alive(pid):
            await asyncio.to_thread(self._terminate_group, pid)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = self._read_task(task_id)
            if current.get("status") in FINAL_STATES:
                return {
                    "task_id": task_id,
                    "status": current["status"],
                    "cancelled": current["status"] == "cancelled",
                }
            await asyncio.sleep(0.05)
        current = self._read_task(task_id)
        if not self._pid_alive(current.get("server_pid")):
            current.update(status="cancelled", finished_at=time.time())
            self._write_task(current)
        return {
            "task_id": task_id,
            "status": current.get("status"),
            "cancelled": current.get("status") == "cancelled",
        }


class SessionBridge:
    """Resolve one bridge from MCP roots, without guessing in ambiguous sessions."""

    def __init__(self, opencode: Path) -> None:
        self.opencode = opencode
        self._bridges: dict[Path, Bridge] = {}
        self._lock = asyncio.Lock()

    async def for_context(self, context: Context) -> Bridge:
        roots: list[Path] = []
        roots_error: Exception | None = None
        try:
            result = await context.session.send_request(
                types.ServerRequest(types.ListRootsRequest()),
                _ClientRoots,
            )
            roots = list(
                dict.fromkeys(root_from_reference(item.uri) for item in result.roots)
            )
        except Exception as exc:
            roots_error = exc

        if len(roots) > 1:
            rendered = ", ".join(str(root) for root in roots)
            raise ValueError(
                "multiple workspace roots were reported; refusing to choose one: "
                f"{rendered}. Set OPENCODE_MCP_PROJECT_ROOT or use an explicit "
                "--project-root for this server."
            )
        if roots:
            root = roots[0]
        else:
            try:
                root = resolve_project_root()
            except ValueError as exc:
                detail = (
                    f" MCP roots/list was unavailable ({roots_error})."
                    if roots_error is not None
                    else " MCP roots/list returned no roots."
                )
                raise ValueError(f"{exc}.{detail}") from exc

        async with self._lock:
            bridge = self._bridges.get(root)
            if bridge is None:
                bridge = Bridge(root, self.opencode)
                self._bridges[root] = bridge
            return bridge


async def _context_bridge(provider: Bridge | SessionBridge, context: Context) -> Bridge:
    if isinstance(provider, Bridge):
        return provider
    return await provider.for_context(context)


def build_server(provider: Bridge | SessionBridge) -> FastMCP:
    server = FastMCP("opencode-worker", log_level="ERROR")

    @server.tool()
    async def run_task(
        context: Context,
        prompt: str,
        timeout_seconds: int = 1800,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Start one background OpenCode task and return its task id."""
        bridge = await _context_bridge(provider, context)
        return await bridge.run_task(prompt, timeout_seconds, paths)

    @server.tool()
    async def task_status(context: Context, task_id: str) -> dict[str, Any]:
        """Return persisted status and bounded output for a task."""
        bridge = await _context_bridge(provider, context)
        return await bridge.task_status(task_id)

    @server.tool()
    async def inspect_changes(
        context: Context,
        task_id: str | None = None,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Read git status/diffs and optionally compare a task baseline."""
        bridge = await _context_bridge(provider, context)
        return await bridge.inspect_changes(task_id, paths)

    @server.tool()
    async def cancel_task(context: Context, task_id: str) -> dict[str, Any]:
        """Safely terminate a queued or running OpenCode task."""
        bridge = await _context_bridge(provider, context)
        return await bridge.cancel_task(task_id)

    return server


def serve(project_root: str | None = None) -> int:
    try:
        root = configured_project_root(project_root)
        opencode = find_opencode()
        provider: Bridge | SessionBridge = (
            Bridge(root, opencode) if root is not None else SessionBridge(opencode)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"opencode-mcp: {exc}", file=sys.stderr)
        return 2
    build_server(provider).run(transport="stdio")
    return 0
