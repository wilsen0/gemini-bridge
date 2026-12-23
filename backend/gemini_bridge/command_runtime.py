"""Run owner-approved local development commands and track their process sessions."""
import asyncio
from collections import OrderedDict
import contextlib
import copy
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Annotated
import uuid

import anyio
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .claude_tool_docs import BASH_DESCRIPTION, BASH_SCHEMA
from .command_cancellation import CommandCancellation
from .command_policy import command_prefix
from .permission_scope import Scope, current_session

ACTIONS = {"run_command", "Bash", "command_status", "stop_command"}
MAX_ACTIVE = 6
MAX_HISTORY = 48
LOG_LIMIT = 256_000
DEFAULT_TAIL_BYTES = 16_000
FOREGROUND_WAIT_CAP = 20.0
STATUS_WAIT_MAX = 35.0
DEFAULT_TIMEOUT_MS = 120_000.0
MAX_TIMEOUT_MS = 600_000.0
WINDOWS_TERMINATE_TIMEOUT = 3.0
WINDOWS_DRAIN_TIMEOUT = 1.5
SESSION_CWDS_LIMIT = 512
# Local Ubuntu patch: pass the common dev/session environment, never secrets.
ENV_ALLOW = (
    "HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE",
    "TZ", "TERM", "TMPDIR",
    "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV", "CONDA_SHLVL", "CONDA_EXE",
    "CONDA_PYTHON_EXE", "_CONDA_EXE", "_CONDA_ROOT", "CONDA_PROMPT_MODIFIER", "PYTHONPATH",
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO",
    "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
    "XDG_SESSION_TYPE", "XDG_SESSION_DESKTOP", "XDG_CURRENT_DESKTOP", "XDG_DATA_DIRS",
    "XDG_CONFIG_DIRS",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "PROXY_PORT",
    "NPM_GLOBAL", "PNPM_HOME", "COREPACK_ENABLE_AUTO_PIN", "PIP_DISABLE_PIP_VERSION_CHECK",
    "TESSDATA_PREFIX",
)
ENV_DENY_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "ACCESS_KEY", "PRIVATE_KEY")
BASH_BIN = shutil.which("bash") or ("/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh")
# Preserve `bash -c` semantics while trapping the shell's final directory.
BASH_WRAPPER = (
    "__gb_cmd=$1\n"
    "__gb_start=$2\n"
    "__gb_pwd_file=$3\n"
    "shift 3\n"
    'cd -- "$__gb_start" || exit 1\n'
    "trap '__gb_rc=$?; pwd -P > \"$__gb_pwd_file\" 2>/dev/null; exit $__gb_rc' EXIT\n"
    'eval "$__gb_cmd"\n'
)


def _local_port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
            return True
    except OSError:
        return False


def _child_env() -> dict:
    env = {
        key: os.environ[key] for key in ENV_ALLOW
        if key in os.environ and not any(marker in key.upper() for marker in ENV_DENY_MARKERS)
    }
    # Mirror the user's interactive .bashrc: enable the local proxy when PROXY_PORT is listening.
    if "http_proxy" not in env and "HTTP_PROXY" not in env and (raw_port := env.get("PROXY_PORT")):
        try:
            port = int(raw_port)
        except ValueError:
            port = 0
        if port and _local_port_open(port):
            proxy = f"http://127.0.0.1:{port}/"
            env.update(
                http_proxy=proxy, https_proxy=proxy, HTTP_PROXY=proxy, HTTPS_PROXY=proxy,
                all_proxy=f"socks5://127.0.0.1:{port}/", ALL_PROXY=f"socks5://127.0.0.1:{port}/",
            )
    return env


async def signal_tree(pid, sig):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
    if sys.platform.startswith("linux") and (pkill := shutil.which("pkill")):
        command = await asyncio.create_subprocess_exec(
            pkill, "-" + sig.name[3:], "-s", str(pid),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await command.wait()


class CommandResult(BaseModel):
    job_id: str
    project: str
    cwd: str
    state: str
    exit_code: int | None
    stdout_tail: str
    stderr_tail: str
    elapsed_seconds: float
    stdout_total_bytes: int = 0
    stderr_total_bytes: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    hint: str | None = None


@dataclass
class Job:
    id: str
    cid: str
    project: str
    cwd: Path
    proc: asyncio.subprocess.Process
    started: float = field(default_factory=time.monotonic)
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    stdout_total: int = 0
    stderr_total: int = 0
    done: asyncio.Event = field(default_factory=asyncio.Event)
    finished: float | None = None
    stop_reason: str | None = None
    windows_job: object | None = None
    background: bool = False
    timeout_seconds: float | None = None
    cwd_key: tuple | None = None
    cwd_root: Path | None = None
    cwd_file: str | None = None

    def result(self, tail_bytes=DEFAULT_TAIL_BYTES):
        state = "running"
        if self.done.is_set():
            state = self.stop_reason or ("succeeded" if self.proc.returncode == 0 else "failed")
        out_bytes = bytes(self.stdout[-tail_bytes:])
        err_bytes = bytes(self.stderr[-tail_bytes:])
        out = out_bytes.decode("utf-8", "replace")
        err = err_bytes.decode("utf-8", "replace")
        out_truncated = self.stdout_total > len(out_bytes)
        err_truncated = self.stderr_total > len(err_bytes)
        hint = None
        if state == "running":
            hint = (
                "Background job started. Do not poll it; call command_status only when you need output or completion."
                if self.background
                else "Command still running. Call command_status(job_id, wait_seconds=35) until state != running."
            )
        elif state == "timed_out":
            hint = (
                f"Command timed out after {self.timeout_seconds:g}s and was stopped. "
                "Re-run with a larger timeout or use run_in_background=true."
                if self.timeout_seconds is not None
                else "Command timed out and was stopped."
            )
        elif out_truncated or err_truncated:
            hint = (
                f"Output was truncated (stdout {self.stdout_total} bytes, stderr {self.stderr_total} bytes). "
                f"Re-run a narrower command (head, sed -n, rg) or call command_status with tail_bytes up to {LOG_LIMIT}."
            )
        return CommandResult(
            job_id=self.id, project=self.project, cwd=str(self.cwd), state=state,
            exit_code=self.proc.returncode if self.done.is_set() else None,
            stdout_tail=out, stderr_tail=err,
            elapsed_seconds=round((self.finished or time.monotonic()) - self.started, 3),
            stdout_total_bytes=self.stdout_total, stderr_total_bytes=self.stderr_total,
            stdout_truncated=out_truncated, stderr_truncated=err_truncated, hint=hint,
        )


class CommandJobs:
    def __init__(self):
        self.jobs = OrderedDict()
        self.starting = 0
        self._watch_tasks = set()
        self.session_cwds = OrderedDict()

    def lookup(self, job_id, cid):
        job = self.jobs.get(job_id)
        if job is None or job.cid != cid:
            raise PermissionError("Unknown command job for this connection.")
        return job

    @staticmethod
    def cwd_key(cid, project):
        session = current_session.get()
        token = session.get("token") if isinstance(session, dict) else None
        return (("chat", token) if token else ("cid", cid), project)

    def session_cwd(self, cid, project, root: Path) -> Path:
        key = self.cwd_key(cid, project)
        cwd = self.session_cwds.get(key)
        if cwd is not None:
            try:
                if cwd.is_dir() and cwd.resolve().is_relative_to(root.resolve()):
                    self.session_cwds.move_to_end(key)
                    return cwd
            except OSError:
                pass
        self.session_cwds.pop(key, None)
        return root

    def _finish_cwd(self, job):
        cwd_file = job.cwd_file
        if not cwd_file:
            return
        job.cwd_file = None
        try:
            text = Path(cwd_file).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            text = ""
        finally:
            Path(cwd_file).unlink(missing_ok=True)
        if not text or job.cwd_key is None or job.cwd_root is None or job.proc.returncode != 0:
            return
        root = job.cwd_root
        try:
            final = Path(text).resolve()
            if final.is_dir() and final.is_relative_to(root.resolve()):
                self.session_cwds[job.cwd_key] = final
                self.session_cwds.move_to_end(job.cwd_key)
                while len(self.session_cwds) > SESSION_CWDS_LIMIT:
                    self.session_cwds.popitem(last=False)
                return
        except OSError:
            pass
        self.session_cwds[job.cwd_key] = root

    async def _deadline(self, job):
        if job.timeout_seconds is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(job.done.wait()), job.timeout_seconds)
        except TimeoutError:
            if not job.done.is_set():
                await self.stop(job, "timed_out")

    async def run(self, command, cwd, cid, project, timeout, background, bind_job=None, prepare_command=None,
                  *, deadline=None, cwd_key=None, cwd_root=None):
        active = self.starting + sum(not job.done.is_set() for job in self.jobs.values())
        if active >= MAX_ACTIVE:
            raise ValueError("Too many commands are running. Stop a job and retry.")
        await anyio.lowlevel.checkpoint_if_cancelled()
        self.starting += 1
        job = None
        cwd_file = None
        try:
            try:
                env = _child_env()
                reply_env = {}
                if prepare_command:
                    command, reply_env = prepare_command(cid, command)
                if os.name != "nt" and cwd_key is not None and cwd_root is not None:
                    fd, cwd_file = tempfile.mkstemp(prefix=".gb-cwd-")
                    os.close(fd)
                    argv = [BASH_BIN, "-c", BASH_WRAPPER, BASH_BIN, command, str(cwd), cwd_file]
                else:
                    argv = [BASH_BIN, "-c", command]
                options = {"start_new_session": True}
                handle = None
                if os.name == "nt":
                    from . import windows_jobs
                    handle, argv = windows_jobs.powershell_job(command)
                    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                    env = windows_jobs.environment()
                env.update(reply_env)
                # Register the spawned process even if cancellation arrives during startup.
                with anyio.CancelScope(shield=True):
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *argv, cwd=cwd, env=env, **options,
                            stdin=asyncio.subprocess.DEVNULL,
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        )
                    except BaseException:
                        if handle is not None:
                            handle.close()
                        if cwd_file:
                            Path(cwd_file).unlink(missing_ok=True)
                        raise
                    job = Job(
                        uuid.uuid4().hex, cid, project, cwd, proc, windows_job=handle, background=background,
                        timeout_seconds=deadline, cwd_key=cwd_key, cwd_root=cwd_root, cwd_file=cwd_file,
                    )
                    cwd_file = None
                    self.jobs[job.id] = job
                    watch_task = asyncio.create_task(self.watch(job))
                    self._watch_tasks.add(watch_task)
                    watch_task.add_done_callback(self._watch_tasks.discard)
                    if bind_job:
                        try:
                            bind_job(lambda: self.stop(job, "interrupted"), lambda: job.result(1).state)
                        except Exception:
                            await self.stop(job)
                            raise
            finally:
                self.starting -= 1
            if not background:
                with anyio.move_on_after(timeout):
                    await job.done.wait()
                if (
                    not job.done.is_set() and deadline is not None and timeout + 0.001 >= deadline
                ):
                    await self.stop(job, "timed_out")
            await anyio.lowlevel.checkpoint_if_cancelled()
            return job.result()
        except asyncio.CancelledError:
            if job is not None:
                with anyio.CancelScope(shield=True):
                    await self.stop(job)
            elif cwd_file:
                Path(cwd_file).unlink(missing_ok=True)
            raise
        except BaseException:
            if job is None and cwd_file:
                Path(cwd_file).unlink(missing_ok=True)
            raise

    async def watch(self, job):
        timer = None

        async def capture(stream, buffer, counter):
            while chunk := await stream.read(8192):
                setattr(job, counter, getattr(job, counter) + len(chunk))
                buffer.extend(chunk)
                del buffer[:-LOG_LIMIT]

        drains = asyncio.gather(
            capture(job.proc.stdout, job.stdout, "stdout_total"),
            capture(job.proc.stderr, job.stderr, "stderr_total"),
        )
        try:
            if job.timeout_seconds is not None:
                timer = asyncio.create_task(self._deadline(job))
            while job.proc.returncode is None:
                await asyncio.sleep(.05)
            if job.windows_job is not None:
                job.windows_job.terminate()
                deadline = time.monotonic() + WINDOWS_TERMINATE_TIMEOUT
                while job.windows_job.has_pending_processes():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for Windows command processes to exit.")
                    await asyncio.sleep(.03)
                try:
                    await asyncio.wait_for(drains, WINDOWS_DRAIN_TIMEOUT)
                except TimeoutError:
                    drains.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await drains
                return
            await signal_tree(job.proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.shield(drains), .5)
            except TimeoutError:
                await signal_tree(job.proc.pid, signal.SIGKILL)
                try:
                    await asyncio.wait_for(drains, .5)
                except TimeoutError:
                    pass
            else:
                await signal_tree(job.proc.pid, signal.SIGKILL)
        except asyncio.CancelledError:
            if job.windows_job is not None:
                job.stop_reason = "failed"
            raise
        except Exception as exc:
            if job.windows_job is None:
                raise
            job.stop_reason = "failed"
            job.stderr.extend(str(exc).encode("utf-8", "replace"))
        finally:
            if timer is not None and not timer.done():
                timer.cancel()
            if not drains.done():
                drains.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await drains
            if job.windows_job is not None:
                job.windows_job.close()
            job.finished = time.monotonic()
            self._finish_cwd(job)
            job.done.set()
            finished = [key for key, value in self.jobs.items() if value.done.is_set()]
            for key in finished[:-MAX_HISTORY]:
                self.jobs.pop(key, None)

    async def stop(self, job, reason="cancelled"):
        if not job.done.is_set():
            if job.proc.returncode is None and job.stop_reason is None:
                job.stop_reason = reason
            if job.windows_job is not None:
                if job.proc.returncode is None:
                    job.windows_job.terminate()
                    # The launched process may still be starting the shell.
                    if job.proc.returncode is None:
                        try:
                            job.proc.kill()
                        except ProcessLookupError:
                            pass
                await asyncio.wait_for(job.done.wait(), 5)
                return job.result()
            await signal_tree(job.proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(job.done.wait(), 1)
            except TimeoutError:
                await signal_tree(job.proc.pid, signal.SIGKILL)
                await asyncio.wait_for(job.done.wait(), 3)
        return job.result()

    async def shutdown(self):
        await asyncio.gather(*(self.stop(job) for job in list(self.jobs.values())
                               if not job.done.is_set()), return_exceptions=True)


def register_commands(ctx):
    jobs = CommandJobs()
    mcp = ctx.mcp
    mcp.command_cancellation = CommandCancellation()

    def resolve(resolver, cid, action, arguments):
        if action in ("command_status", "stop_command"):
            job = jobs.lookup(arguments["job_id"], cid)
            return Scope(job.project, (), [], f"{action} {job.id}")
        command = arguments["command"]
        if not command.strip() or "\0" in command:
            raise ValueError("Provide a non-empty shell command without NUL characters.")
        if action == "Bash":
            _, _, checkout = resolver.select(None, None)
            cwd = checkout
            project = resolver.owner(checkout)
            current_cwd = jobs.session_cwd(cid, project, checkout)
        else:
            _, _, checkout = resolver.select(arguments["project"], arguments["worktree"])
            cwd = resolver.projects.path(checkout, arguments["cwd"])
            project = resolver.owner(cwd)
            current_cwd = cwd
        if not cwd.is_dir():
            raise PermissionError("Command working directory must belong to the registered project.")
        return Scope(project, ("command",), [str(checkout if action == "Bash" else cwd)],
                     f"{action} · {cwd}"[:1800],
                     command_prefix=command_prefix(command), impact_key="approval.impact.run_command",
                     impact_args={"cwd": str(current_cwd)},
                     checkout=str(checkout) if action == "Bash" else None)

    @mcp.tool(description=BASH_DESCRIPTION, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def Bash(
        command: Annotated[str, Field(description="The command to execute")],
        timeout: Annotated[float, Field(
            gt=0, le=MAX_TIMEOUT_MS,
            description="Optional timeout in milliseconds (max 600000 for a foreground command)",
        )] = DEFAULT_TIMEOUT_MS,
        description: Annotated[str, Field(
            description='Clear, concise description of what this command does in active voice. Never use words like "complex" or "risk" in the description - just describe what it does.\n\nSay what the command does in plain words: do not echo the command\'s text, its flags, or file paths - the user reads this description, often without seeing the command.\n\nFor simple commands (git, npm, standard CLI tools), keep it brief (5-10 words):\n- ls → "List files in current directory"\n- git status → "Show working tree status"\n- npm install → "Install package dependencies"\n\nFor commands that are harder to parse at a glance (piped commands, obscure flags, etc.), add enough context to clarify what it does:\n- find . -name "*.tmp" -exec rm {} \\; → "Find and delete all .tmp files recursively"\n- git reset --hard origin/main → "Discard all local changes and match remote main"\n- curl -s url | jq \'.data[]\' → "Fetch JSON from URL and extract data array elements"',
        )] = "",
        run_in_background: Annotated[bool, Field(
            description="Set to true to run this command in the background.",
        )] = False,
        dangerouslyDisableSandbox: Annotated[bool, Field(
            description="Set this to true to dangerously override sandbox mode and run commands without sandboxing.",
        )] = False,
    ) -> CommandResult:
        """Execute a bash command in the session project with foreground handoff, timeout and background jobs."""
        _ = description, dangerouslyDisableSandbox
        cid, scope, _ = ctx.current_call()
        root = Path(scope.targets[0])
        cwd = jobs.session_cwd(cid, scope.project, root)
        timeout_seconds = float(timeout) / 1000.0
        wait_seconds = min(timeout_seconds, FOREGROUND_WAIT_CAP)
        deadline = None if run_in_background else timeout_seconds
        return await jobs.run(
            command, cwd, cid, scope.project, wait_seconds, run_in_background,
            bind_job=getattr(ctx.mcp.permissions, "bind_job", None),
            prepare_command=getattr(ctx.mcp.permissions, "prepare_command", None),
            deadline=deadline,
            cwd_key=None if run_in_background else jobs.cwd_key(cid, scope.project),
            cwd_root=None if run_in_background else root,
        )

    bash_tool = mcp._tool_manager.get_tool("Bash")
    if bash_tool is None:
        raise RuntimeError("Tool 'Bash' was not registered.")
    bash_tool.parameters = copy.deepcopy(BASH_SCHEMA)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
    async def run_command(command: Annotated[str, Field(min_length=1, max_length=32000)],
                          cwd: str = ".",
                          timeout_seconds: Annotated[float, Field(
                              gt=0, le=1800,
                              description=(
                                  "Foreground wait in seconds (capped at 20s before handing off to "
                                  "command_status so MCP clients do not time out). Larger values are "
                                  "accepted for backwards compatibility and clamped to 20s."
                              ),
                          )] = FOREGROUND_WAIT_CAP,
                          background: bool = False, project: str | None = None,
                          worktree: str | None = None) -> CommandResult:
        """Run a local shell command via bash -c in a registered project checkout (在本机项目目录运行终端命令、测试或构建脚本). The working directory is project-scoped and commands use the local OS account and common dev/session environment (conda/venv, proxy, SSH agent, DISPLAY). Foreground wait is capped at 20 seconds because the Gemini MCP client aborts near 60-90s; when state=running, call command_status(job_id, wait_seconds=35) until finished and use stop_command to abort. Use background=true for dev servers or detached jobs — do NOT use shell & or nohup, because leftover processes in the command session are terminated when the shell exits. stdout_tail/stderr_tail contain the tail of each stream (default 16 KB, max 256 KB via command_status); check stdout_truncated/stderr_truncated and total bytes, and re-run a narrower command (head, sed -n, rg) when truncated. Keep commands under 32000 characters."""
        # The Gemini Web MCP client aborts a single request between 60 and 90 seconds
        # (a 90-second response was dropped client-side), so hand off early: return
        # job_id first, then let command_status short-polling carry the wait.
        timeout_seconds = min(timeout_seconds, FOREGROUND_WAIT_CAP)
        cid, scope, _ = ctx.current_call()
        return await jobs.run(command, Path(scope.targets[0]), cid, scope.project, timeout_seconds, background,
                              bind_job=getattr(ctx.mcp.permissions, "bind_job", None),
                              prepare_command=getattr(ctx.mcp.permissions, "prepare_command", None))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def command_status(job_id: str, tail_bytes: Annotated[int, Field(ge=1, le=LOG_LIMIT)] = DEFAULT_TAIL_BYTES,
                             wait_seconds: Annotated[float, Field(ge=0, le=STATUS_WAIT_MAX)] = 0) -> CommandResult:
        """Read the last stdout and stderr, status and exit code of your command. tail_bytes controls how many bytes of each stream tail to return (default 16000, max 256000). wait_seconds (0-35) keeps this call open until the command finishes or the wait elapses; steering messages also end the wait without stopping the command. Repeat only for finite foreground jobs whose result is still needed."""
        cid, _, _ = ctx.current_call()
        job = jobs.lookup(job_id, cid)
        if wait_seconds and not job.done.is_set():
            pending_steer = getattr(ctx.mcp.permissions, "pending_steer", None)
            with anyio.move_on_after(wait_seconds):
                while not job.done.is_set():
                    if pending_steer and pending_steer(cid):
                        break
                    with anyio.move_on_after(0.25):
                        await job.done.wait()
        return job.result(tail_bytes)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def stop_command(job_id: str) -> CommandResult:
        """Stop your command's local process session and retain its last output."""
        cid, _, _ = ctx.current_call()
        return await jobs.stop(jobs.lookup(job_id, cid))

    ctx.register_tools(ACTIONS, resolve)
    ctx.shutdown.append(jobs.shutdown)
