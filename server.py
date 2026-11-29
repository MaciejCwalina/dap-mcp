#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp>=2.2,<3"]
# ///
"""MCP server that gives Claude a VS Code-style debugger.

It speaks the Debug Adapter Protocol (the same protocol VS Code uses) to:
  - gdb -i dap   for C, C++, Rust and anything else gdb understands
  - dlv dap      for Go
  - lldb-dap     for Windows programs in a VM, started over SSH and reached over TCP

One debug session at a time. Breakpoints persist across sessions, like in an editor.
"""

import argparse
import asyncio
import base64
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import urllib.request
import zipfile
from pathlib import Path, PureWindowsPath

from mcp.server.mcpserver import MCPServer

SOURCE_CONTEXT_LINES = 5
MAX_CHILDREN = 100
MAX_VALUE_LENGTH = 400

# Windows adapter: lldb-dap in a VM, started over SSH, reached over TCP.
# The default VM; each Windows session can pick another one by its ssh alias (host=...).
WINDOWS_SSH_ALIAS = os.environ.get("DAP_MCP_WINDOWS_SSH", "win11-dev")
# Address of the default VM; other VMs are reached at the HostName ssh resolves for them.
WINDOWS_HOST_OVERRIDE = os.environ.get("DAP_MCP_WINDOWS_HOST")
WINDOWS_PORT = int(os.environ.get("DAP_MCP_WINDOWS_PORT", "4711"))
# Where `server.py deploy <alias>` installs lldb-dap and Python in a VM without LLVM.
WINDOWS_DEPLOY_DIRECTORY = "C:\\cocoon-dev\\dap-mcp"
WINDOWS_BUNDLE_CACHE = Path(os.environ.get("DAP_MCP_BUNDLE_CACHE", Path.home() / ".cache" / "dap-mcp"))
# The VM whose LLVM install the deploy bundle is copied from, and the Python it gets.
WINDOWS_LLVM_INSTALL = "C:/Program Files/LLVM"
WINDOWS_PYTHON_EMBED_URL = os.environ.get(
    "DAP_MCP_PYTHON_EMBED_URL", "https://www.python.org/ftp/python/3.15.2/python-3.15.2-embed-amd64.zip")
SSH_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
WINDOWS_STARTUP_TIMEOUT = 60
WINDOWS_SUPERVISOR = Path(__file__).resolve().parent / "windows_supervisor.ps1"
WINDOWS_ADAPTER_NAMES = ("windows", "remote", "remote-lldb")
WINDOWS_PATH_PATTERN = re.compile(r"^[A-Za-z]:[\\/]")
# lldb on Windows only looks for a PDB at the path recorded in the binary, which for a
# cross-compiled binary is the Linux build path. Load <module>.pdb from beside each module.
LOAD_NEIGHBOUR_PDBS = [
    "?script import os",
    "?script _ = [lldb.debugger.HandleCommand('target symbols add \"%s\"' % pdb) "
    "for module in lldb.target.module_iter() "
    "for pdb in [os.path.splitext(str(module.GetFileSpec()))[0] + '.pdb'] "
    "if os.path.isfile(pdb) and str(module.GetSymbolFileSpec()) != pdb]",
]


class DapError(Exception):
    pass


class DapClient:
    """Minimal async DAP client: framing, request/response matching, event log."""

    def __init__(self, reader: asyncio.StreamReader, writer):
        self.reader = reader
        self.writer = writer
        self.sequence = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.events: list[dict] = []
        self.event_condition = asyncio.Condition()
        self.output: list[str] = []
        self.closed = False
        self.reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self):
        try:
            while True:
                content_length = None
                while True:
                    raw_line = await self.reader.readline()
                    if not raw_line:
                        raise EOFError
                    line = raw_line.decode(errors="replace")
                    header_position = line.find("Content-Length:")
                    if header_position >= 0:
                        # Anything before the header is stray text (e.g. inferior output).
                        if header_position > 0:
                            self.output.append(line[:header_position])
                        content_length = int(line[header_position + len("Content-Length:"):].strip())
                    elif line.strip() == "" and content_length is not None:
                        break
                    elif line.strip():
                        self.output.append(line)
                body = await self.reader.readexactly(content_length)
                await self._dispatch(json.loads(body))
        except (EOFError, asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            self.closed = True
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(DapError("debug adapter exited"))
            async with self.event_condition:
                self.event_condition.notify_all()

    async def _dispatch(self, message: dict):
        kind = message.get("type")
        if kind == "response":
            future = self.pending.pop(message.get("request_seq"), None)
            if future and not future.done():
                future.set_result(message)
        elif kind == "event":
            if message.get("event") == "output":
                body = message.get("body", {})
                if body.get("category") not in ("telemetry", "important"):
                    self.output.append(body.get("output", ""))
            async with self.event_condition:
                self.events.append(message)
                self.event_condition.notify_all()
        elif kind == "request":
            # Reverse requests (runInTerminal, startDebugging) are not supported.
            await self._send({
                "seq": 0, "type": "response", "request_seq": message.get("seq"),
                "command": message.get("command"), "success": False, "message": "not supported",
            })

    async def _send(self, message: dict):
        body = json.dumps(message).encode()
        self.writer.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await self.writer.drain()

    async def send_request(self, command: str, arguments: dict | None = None) -> asyncio.Future:
        if self.closed:
            raise DapError("debug adapter is not running")
        self.sequence += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.sequence] = future
        message = {"seq": self.sequence, "type": "request", "command": command}
        if arguments is not None:
            message["arguments"] = arguments
        await self._send(message)
        return future

    @staticmethod
    def check(command: str, response: dict) -> dict:
        if not response.get("success"):
            error = response.get("body", {}).get("error", {})
            detail = error.get("format", "") if isinstance(error, dict) else ""
            raise DapError(f"{command} failed: {response.get('message', '')} {detail}".strip())
        return response.get("body") or {}

    async def request(self, command: str, arguments: dict | None = None, timeout: float = 30) -> dict:
        future = await self.send_request(command, arguments)
        try:
            response = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise DapError(f"{command} timed out after {timeout}s")
        return self.check(command, response)

    async def wait_for_event(self, names: set[str], start_index: int, timeout: float) -> dict | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with self.event_condition:
            while True:
                for event in self.events[start_index:]:
                    if event.get("event") in names:
                        return event
                if self.closed:
                    return None
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(self.event_condition.wait(), remaining)
                except TimeoutError:
                    return None


class Session:
    def __init__(self, adapter: str, client: DapClient, process, extra_cleanup=None, shutdown=None):
        self.adapter = adapter
        self.client = client
        self.process = process
        self.extra_cleanup = extra_cleanup or []
        # Optional coroutine function run after disconnect, before the process is killed.
        self.shutdown = shutdown
        self.capabilities: dict = {}
        self.state = "starting"
        self.stopped_thread_id: int | None = None
        self.resume_cursor = 0
        self.output_cursor = 0
        self.exit_code = None
        self.terminal_master: int | None = None
        # (prefix recorded in the debug info, prefix on this host), for binaries built elsewhere.
        self.path_map: list[tuple[str, str]] = []
        # Windows only: the VM's ssh alias and the lldb-dap.exe running there.
        self.host: str | None = None
        self.adapter_path: str | None = None

    def to_adapter_path(self, host_path: str) -> str:
        for recorded, local in self.path_map:
            if host_path == local or host_path.startswith(local.rstrip("/") + "/"):
                remainder = host_path[len(local.rstrip("/")):]
                return recorded.rstrip("/\\") + (remainder.replace("/", "\\") if is_windows_path(recorded) else remainder)
        return host_path

    def from_adapter_path(self, adapter_path: str) -> str:
        for recorded, local in self.path_map:
            prefix = recorded.rstrip("/\\")
            separator = adapter_path[len(prefix):len(prefix) + 1]
            if adapter_path.startswith(prefix) and separator in ("", "/", "\\"):
                return local.rstrip("/") + adapter_path[len(prefix):].replace("\\", "/")
        return adapter_path

    def new_output(self) -> str:
        text = "".join(self.client.output[self.output_cursor:])
        self.output_cursor = len(self.client.output)
        return text

    async def close(self):
        if not self.client.closed:
            try:
                await self.client.request("disconnect", {"terminateDebuggee": True}, timeout=5)
            except DapError:
                pass
        if self.shutdown is not None:
            await self.shutdown()
        if self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
            await self.process.wait()
        for cleanup in self.extra_cleanup:
            try:
                cleanup()
            except OSError:
                pass


mcp = MCPServer(
    "debugger",
    instructions=(
        "Interactive debugger for C, C++, Rust (gdb), Go (Delve) and Windows programs in the dev VM "
        "(adapter=\"windows\", lldb-dap), driven over the Debug Adapter Protocol like VS Code. Prefer it over "
        "reasoning from source when behaviour is unclear: set breakpoints, launch, step, inspect variables and "
        "evaluate expressions. Build C/C++ with -g -O0 first."
    ),
)
session: Session | None = None
# file path -> {line: {"condition":..., "hitCondition":..., "logMessage":...}}
source_breakpoints: dict[str, dict[int, dict]] = {}
# function name -> {"condition":...}
function_breakpoints: dict[str, dict] = {}
# last adapter-reported status, keyed by (path, line) or function name
breakpoint_status: dict = {}


def truncate(text: str, limit: int = MAX_VALUE_LENGTH) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else "…(truncated)…\n" + text[-limit:]


def is_go_binary(path: Path) -> bool:
    try:
        with open(path, "rb") as binary:
            return b".go.buildinfo" in binary.read(64 * 1024 * 1024)
    except OSError:
        return False


def is_windows_path(path: str) -> bool:
    return bool(WINDOWS_PATH_PATTERN.match(path))


def detect_adapter(program: Path) -> str:
    if program.is_dir() or program.suffix == ".go":
        return "go"
    if program.is_file() and is_go_binary(program):
        return "go-exec"
    return "gdb"


def require_session() -> Session:
    if session is None or session.client.closed:
        raise DapError("no active debug session; use debug_launch or debug_attach first")
    return session


def require_stopped() -> Session:
    active = require_session()
    if active.state != "stopped":
        raise DapError(f"program is {active.state}, not stopped; use debug_pause or debug_wait")
    return active


async def drain_stream(stream: asyncio.StreamReader, sink: list[str]):
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return
        sink.append(chunk.decode(errors="replace"))


def open_inferior_terminal(sink: list[str]) -> tuple[int, int, str]:
    master, slave = os.openpty()
    attributes = termios.tcgetattr(slave)
    attributes[1] &= ~termios.ONLCR
    attributes[3] &= ~termios.ECHO
    termios.tcsetattr(slave, termios.TCSANOW, attributes)
    os.set_blocking(master, False)

    def on_readable():
        try:
            data = os.read(master, 65536)
        except BlockingIOError:
            return
        except OSError:
            asyncio.get_running_loop().remove_reader(master)
            return
        sink.append(data.decode(errors="replace"))

    asyncio.get_running_loop().add_reader(master, on_readable)
    return master, slave, os.ttyname(slave)


def supervisor_command(listen_host: str, port: int) -> str:
    """The remote command: windows_supervisor.ps1 run inside the SSH login shell (see its header)."""
    script_lines = [line for line in WINDOWS_SUPERVISOR.read_text().splitlines() if not line.lstrip().startswith("#")]
    encoded = base64.b64encode("\n".join(script_lines).encode("utf-16-le")).decode()
    script = f"[Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('{encoded}'))"
    return f"$input | & ([scriptblock]::Create({script})) '{listen_host}' {port} '{WINDOWS_DEPLOY_DIRECTORY}'"


def check_ssh_alias(alias: str) -> str:
    if not SSH_ALIAS_PATTERN.match(alias):
        raise DapError(f"{alias!r} is not an ssh host alias (e.g. {WINDOWS_SSH_ALIAS}, srv-1)")
    return alias


async def resolve_windows_address(alias: str) -> str:
    """The IPv4 address lldb-dap listens on and is reached at: the alias's HostName in ssh_config."""
    if alias == WINDOWS_SSH_ALIAS and WINDOWS_HOST_OVERRIDE:
        return WINDOWS_HOST_OVERRIDE
    process = await asyncio.create_subprocess_exec(
        "ssh", "-G", alias, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    output, errors = await process.communicate()
    hostname = next((line.split(None, 1)[1] for line in output.decode().splitlines() if line.startswith("hostname ")), None)
    if process.returncode != 0 or not hostname:
        raise DapError(f"ssh -G {alias} failed: {errors.decode().strip()}")
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(hostname, WINDOWS_PORT, family=socket.AF_INET)
    except socket.gaierror as error:
        raise DapError(f"cannot resolve {hostname} (HostName of {alias}): {error}")
    return addresses[0][4][0]


async def start_windows_adapter(alias: str) -> Session:
    if not shutil.which("ssh"):
        raise DapError("ssh not found")
    check_ssh_alias(alias)
    address = await resolve_windows_address(alias)
    process = await asyncio.create_subprocess_exec(
        "ssh", "-T", *SSH_OPTIONS,
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        alias, supervisor_command(address, WINDOWS_PORT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    ssh_errors: list[str] = []
    asyncio.create_task(drain_stream(process.stderr, ssh_errors))
    supervisor_lines: list[str] = []
    ready_line = ""

    async def kill_ssh():
        if process.returncode is None:
            process.kill()
            await process.wait()

    try:
        while True:
            raw_line = await asyncio.wait_for(process.stdout.readline(), 60)
            if not raw_line:
                await asyncio.sleep(0.2)
                raise DapError(f"ssh {alias} ended before lldb-dap was ready: "
                               f"{''.join(ssh_errors).strip() or ' '.join(supervisor_lines) or 'no output'}")
            line = raw_line.decode(errors="replace").strip()
            if line.startswith("DAPMCP-READY"):
                ready_line = line
                break
            if line.startswith("DAPMCP-MISSING"):
                raise DapError(f"{alias} cannot run the debugger: {line.removeprefix('DAPMCP-MISSING ')}. "
                               f"Install LLVM for Windows there, or deploy lldb-dap with: "
                               f"uv run --script {Path(__file__).resolve()} deploy {alias}")
            if line.startswith("DAPMCP-ERROR"):
                raise DapError(f"in {alias}: {line.removeprefix('DAPMCP-ERROR ')}")
            if line.startswith("DAPMCP-"):
                supervisor_lines.append(line)
    except TimeoutError:
        await kill_ssh()
        raise DapError(f"lldb-dap in {alias} did not start within 60s")
    except DapError:
        await kill_ssh()
        raise

    connection = None
    last_error: Exception | None = None
    for _ in range(20):
        try:
            connection = await asyncio.wait_for(asyncio.open_connection(address, WINDOWS_PORT), 5)
            break
        except (OSError, TimeoutError) as error:
            last_error = error
            await asyncio.sleep(0.25)
    if connection is None:
        await kill_ssh()
        raise DapError(f"could not connect to lldb-dap in {alias} at {address}:{WINDOWS_PORT}: {last_error}")
    reader, writer = connection
    client = DapClient(reader, writer)
    client.output.extend(f"{line.removeprefix('DAPMCP-INFO ')}\n" for line in supervisor_lines if line.startswith("DAPMCP-INFO"))
    asyncio.create_task(drain_stream(process.stdout, supervisor_lines))

    async def stop_remote_adapter():
        writer.close()
        if process.returncode is not None:
            return
        try:
            process.stdin.write(b"QUIT\n")
            await process.stdin.drain()
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 15)
        except (OSError, TimeoutError):
            pass

    new_session = Session("windows", client, process, shutdown=stop_remote_adapter)
    new_session.host = alias
    new_session.adapter_path = ready_line.split(None, 2)[2] if len(ready_line.split(None, 2)) == 3 else None
    return new_session


async def start_adapter(adapter: str, working_directory: str | None = None, host: str | None = None) -> Session:
    if adapter == "windows":
        return await start_windows_adapter(host or WINDOWS_SSH_ALIAS)
    if adapter == "gdb":
        if not shutil.which("gdb"):
            raise DapError("gdb not found")
        output_sink: list[str] = []
        master, slave, tty_name = open_inferior_terminal(output_sink)
        process = await asyncio.create_subprocess_exec(
            "gdb", "-q", "-i", "dap",
            "-iex", "set debuginfod enabled off",
            "-iex", "set pagination off",
            "-iex", "set confirm off",
            "-iex", f"set inferior-tty {tty_name}",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        client = DapClient(process.stdout, process.stdin)
        client.output = output_sink
        asyncio.create_task(drain_stream(process.stderr, []))

        def close_terminal():
            asyncio.get_running_loop().remove_reader(master)
            os.close(master)
            os.close(slave)

        new_session = Session("gdb", client, process, [close_terminal])
        new_session.terminal_master = master
        return new_session

    if not shutil.which("dlv"):
        raise DapError("dlv (Delve) not found")
    process = await asyncio.create_subprocess_exec(
        "dlv", "dap", "--listen", "127.0.0.1:0",
        cwd=working_directory,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    first_line = (await asyncio.wait_for(process.stdout.readline(), 15)).decode()
    match = re.search(r"([\d.]+):(\d+)", first_line)
    if not match:
        process.kill()
        raise DapError(f"could not start dlv dap: {first_line.strip()}")
    reader, writer = await asyncio.open_connection(match.group(1), int(match.group(2)))
    client = DapClient(reader, writer)
    asyncio.create_task(drain_stream(process.stdout, client.output))
    return Session("go", client, process, [writer.close])


async def push_source_breakpoints(active: Session, path: str):
    lines = sorted(source_breakpoints.get(path, {}))
    breakpoints = []
    for line in lines:
        spec = {"line": line}
        spec.update({key: value for key, value in source_breakpoints[path][line].items() if value})
        breakpoints.append(spec)
    body = await active.client.request("setBreakpoints", {
        "source": {"path": active.to_adapter_path(path), "name": Path(path).name},
        "breakpoints": breakpoints,
    })
    for line, result in zip(lines, body.get("breakpoints", [])):
        breakpoint_status[(path, line)] = result
    if not lines:
        for key in [key for key in breakpoint_status if isinstance(key, tuple) and key[0] == path]:
            del breakpoint_status[key]


async def push_function_breakpoints(active: Session, extra: list[str] = ()):
    names = list(function_breakpoints) + [name for name in extra if name not in function_breakpoints]
    breakpoints = []
    for name in names:
        spec = {"name": name}
        spec.update({key: value for key, value in function_breakpoints.get(name, {}).items() if value})
        breakpoints.append(spec)
    body = await active.client.request("setFunctionBreakpoints", {"breakpoints": breakpoints})
    for name, result in zip(names, body.get("breakpoints", [])):
        breakpoint_status[name] = result


def format_breakpoint_status(result: dict | None) -> str:
    if result is None:
        return "pending (no session)"
    if result.get("verified"):
        location = f" at line {result['line']}" if result.get("line") else ""
        return f"verified{location}"
    return f"NOT verified: {result.get('message', 'unknown reason')}"


def source_context(path: str, line: int, context: int = SOURCE_CONTEXT_LINES) -> str:
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return f"(source not available: {path})"
    first = max(1, line - context)
    last = min(len(lines), line + context)
    width = len(str(last))
    rendered = []
    for number in range(first, last + 1):
        marker = "→" if number == line else " "
        rendered.append(f"{marker} {number:>{width}} │ {lines[number - 1]}")
    return "\n".join(rendered)


async def gdb_signal(active: Session, variable: str) -> str | None:
    """gdb's DAP events don't name signals; read them from gdb's convenience variables."""
    if active.adapter != "gdb":
        return None
    try:
        body = await active.client.request("evaluate", {"expression": f"print {variable}", "context": "repl"}, timeout=5)
    except DapError:
        return None
    match = re.search(r"=\s*(\d+)", body.get("result", ""))
    if not match:
        return None
    number = int(match.group(1))
    try:
        return f"{signal.Signals(number).name} ({number})"
    except ValueError:
        return f"signal {number}"


def format_frame(index: int, frame: dict) -> str:
    source = frame.get("source") or {}
    location = source.get("path") or source.get("name") or frame.get("instructionPointerReference", "?")
    line = f":{frame['line']}" if frame.get("line") else ""
    return f"#{index} {frame.get('name', '?')}  {location}{line}"


async def fetch_stack(active: Session, thread_id: int, levels: int) -> list[dict]:
    body = await active.client.request("stackTrace", {"threadId": thread_id, "startFrame": 0, "levels": levels})
    frames = body.get("stackFrames", [])
    if active.path_map:
        for frame in frames:
            source = frame.get("source") or {}
            if source.get("path"):
                source["path"] = active.from_adapter_path(source["path"])
    return frames


async def resolve_frame(active: Session, frame_index: int, thread_id: int | None) -> tuple[int, dict]:
    thread = thread_id or active.stopped_thread_id
    if thread is None:
        raise DapError("no stopped thread")
    frames = await fetch_stack(active, thread, frame_index + 1)
    if frame_index >= len(frames):
        raise DapError(f"frame #{frame_index} does not exist (stack depth {len(frames)})")
    return thread, frames[frame_index]


async def describe_stop(active: Session, event: dict | None, timeout: float) -> str:
    if event is None:
        if active.client.closed:
            active.state = "exited"
            return "Debug adapter exited.\n" + tail(active.new_output())
        output = active.new_output()
        report = f"Program still running after {timeout}s (no breakpoint hit). Use debug_wait to keep waiting or debug_pause to break in."
        return report + (f"\n\nProgram output:\n{tail(output)}" if output else "")

    name = event.get("event")
    body = event.get("body", {})
    if name in ("exited", "terminated"):
        active.state = "exited"
        if name == "exited":
            active.exit_code = body.get("exitCode")
        else:
            exited = await active.client.wait_for_event({"exited"}, 0, 0.5)
            if exited:
                active.exit_code = exited.get("body", {}).get("exitCode")
        killed_by = await gdb_signal(active, "$_exitsignal")
        await asyncio.sleep(0.2 if active.adapter == "gdb" else 0.6)  # let trailing output arrive
        output = active.new_output()
        report = f"Program was killed by {killed_by}." if killed_by else f"Program exited (exit code {active.exit_code})."
        return report + (f"\n\nProgram output:\n{tail(output)}" if output else "")

    active.state = "stopped"
    thread_id = body.get("threadId")
    if thread_id is None:
        threads = (await active.client.request("threads")).get("threads", [])
        thread_id = threads[0]["id"] if threads else None
    active.stopped_thread_id = thread_id

    reason = body.get("reason", "?")
    detail = body.get("description") or body.get("text") or ""
    if reason == "signal" and not detail:
        detail = await gdb_signal(active, "$_siginfo.si_signo") or ""
    lines = [f"Stopped: {reason}" + (f" — {detail}" if detail and detail != reason else "") + f" (thread {thread_id})"]

    if thread_id is not None:
        frames = await fetch_stack(active, thread_id, 6)
        if frames:
            top = frames[0]
            source = top.get("source") or {}
            if source.get("path") and top.get("line"):
                lines.append(f"\n{source['path']}:{top['line']} in {top.get('name')}")
                lines.append(source_context(source["path"], top["line"]))
            lines.append("\nCall stack (top 6):")
            lines.extend(format_frame(index, frame) for index, frame in enumerate(frames))

    output = active.new_output()
    if output:
        lines.append(f"\nProgram output since last stop:\n{tail(output)}")
    return "\n".join(lines)


async def resume(active: Session, command: str, arguments: dict, timeout: float) -> str:
    active.resume_cursor = len(active.client.events)
    active.state = "running"
    await active.client.request(command, arguments)
    event = await active.client.wait_for_event({"stopped", "exited", "terminated"}, active.resume_cursor, timeout)
    return await describe_stop(active, event, timeout)


async def configure_and_start(active: Session, request: str, arguments: dict, stop_on_entry: bool, timeout: float) -> str:
    client = active.client
    active.capabilities = await client.request("initialize", {
        "clientID": "claude-code", "clientName": "Claude Code", "adapterID": active.adapter,
        "linesStartAt1": True, "columnsStartAt1": True, "pathFormat": "path",
        "supportsVariableType": True, "supportsRunInTerminalRequest": False,
    })
    start_future = await client.send_request(request, arguments)
    # lldb-dap in the VM can take a while to create the process (e.g. while Defender scans a
    # freshly copied .exe), so give it a startup budget independent of the stop timeout.
    startup_timeout = max(timeout, WINDOWS_STARTUP_TIMEOUT) if active.adapter == "windows" else timeout
    initialized_task = asyncio.create_task(client.wait_for_event({"initialized"}, 0, startup_timeout))
    done, _ = await asyncio.wait({start_future, initialized_task}, timeout=startup_timeout, return_when=asyncio.FIRST_COMPLETED)
    if start_future in done:
        DapClient.check(request, start_future.result())
        await initialized_task
    if not initialized_task.done() or initialized_task.result() is None:
        initialized_task.cancel()
        raise DapError(f"adapter never sent 'initialized'. Output:\n{tail(''.join(client.output))}")

    for path in list(source_breakpoints):
        await push_source_breakpoints(active, path)
    entry = ["main.main" if active.adapter == "go" else "main"] if stop_on_entry and request == "launch" else []
    if function_breakpoints or entry:
        await push_function_breakpoints(active, entry)

    active.resume_cursor = len(client.events)
    active.state = "running"
    if active.capabilities.get("supportsConfigurationDoneRequest", True):
        await client.request("configurationDone")
    DapClient.check(request, await asyncio.wait_for(start_future, startup_timeout))

    if request == "attach":
        # Attaching usually stops the process; if not, pause it so it can be inspected.
        event = await client.wait_for_event({"stopped", "exited", "terminated"}, active.resume_cursor, 3)
        if event is None:
            await client.request("pause", {"threadId": 1})
            event = await client.wait_for_event({"stopped", "exited", "terminated"}, active.resume_cursor, 5)
        return await describe_stop(active, event, 5)

    event = await client.wait_for_event({"stopped", "exited", "terminated"}, active.resume_cursor, timeout)
    report = await describe_stop(active, event, timeout)
    if entry and active.state == "stopped" and not any(name in function_breakpoints for name in entry):
        # Drop the temporary entry breakpoint once we're there.
        await push_function_breakpoints(active)
        for name in entry:
            breakpoint_status.pop(name, None)
    return report


async def replace_session(adapter: str, working_directory: str | None = None, host: str | None = None) -> Session:
    global session
    if session is not None:
        await session.close()
        session = None
    session = await start_adapter(adapter, working_directory, host)
    return session


def windows_path_map(source_map: dict[str, str] | None) -> list[tuple[str, str]]:
    # Mapped here rather than with lldb's target.source-map, which rejects host paths
    # because they do not exist in the VM.
    return [(recorded, str(Path(local).expanduser().resolve())) for recorded, local in (source_map or {}).items()]


async def launch_windows(program: str, args: list[str] | None, cwd: str | None, env: dict[str, str] | None,
                         stop_on_entry: bool, source_map: dict[str, str] | None, timeout: float, host: str | None) -> str:
    if not is_windows_path(program):
        return f"Error: {program} is not a Windows path; give the .exe's path in the VM, e.g. C:/dir/app.exe"
    program_path = PureWindowsPath(program)
    arguments = {
        "program": str(program_path), "args": args or [], "cwd": str(PureWindowsPath(cwd) if cwd else program_path.parent),
        "stopOnEntry": False, "preRunCommands": LOAD_NEIGHBOUR_PDBS,
    }
    if env:
        arguments["env"] = env
    try:
        active = await replace_session("windows", host=host)
        active.path_map = windows_path_map(source_map)
        return await configure_and_start(active, "launch", arguments, stop_on_entry, timeout)
    except DapError as error:
        output = tail(session.new_output()) if session else ""
        return f"Error: {error}" + (f"\n\nAdapter output:\n{output}" if output.strip() else "")


@mcp.tool()
async def debug_launch(
    program: str,
    args: list[str] | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    adapter: str = "auto",
    go_mode: str | None = None,
    build_flags: str | None = None,
    stop_on_entry: bool = False,
    source_map: dict[str, str] | None = None,
    timeout: float = 60,
    host: str | None = None,
) -> str:
    """Start debugging a program (like pressing F5 in VS Code). Replaces any running session.

    program: C/C++/Rust: path to an executable built with debug info (-g, ideally -O0).
             Go: a package directory, a main .go file, or a Go binary.
             Windows: the .exe's path inside the VM, e.g. "C:/cocoon-dev/app/app.exe".
    adapter: "auto" (default; picks Delve for Go, "windows" for a C:/... path or a host, gdb otherwise),
             "gdb", "go", or "windows" (lldb-dap in the dev VM, started over SSH; binaries
             cross-compiled with llvm-mingw `-g -gcodeview -O0 -Wl,--pdb=`, .pdb copied next to the .exe).
    go_mode: Go only — "debug" (build & run package, default for dirs/.go), "test" (debug the
             package's tests; pass args like ["-test.run", "TestName"]), or "exec" (prebuilt binary).
    build_flags: Go only, e.g. "-tags=integration".
    stop_on_entry: break at main() (main.main for Go).
    source_map: Windows only, {path recorded in the debug info: path on this host}. Not needed
             when the binary was built on this host: breakpoints use host source paths as-is.
    cwd/env: for Windows, cwd is a VM path (default: the .exe's folder).
    host: Windows only, the VM's ssh alias, e.g. "srv-1" (default: the configured dev VM,
             normally "win11-dev"). A VM without LLVM needs `server.py deploy <alias>` once.
    Existing breakpoints are applied before the program starts. Returns where it stopped
    (with source context and call stack) or that it exited, plus program output.
    """
    if adapter in WINDOWS_ADAPTER_NAMES or (adapter == "auto" and (is_windows_path(program) or host)):
        return await launch_windows(program, args, cwd, env, stop_on_entry, source_map, timeout, host)
    if host:
        return f"Error: host is only for Windows sessions (adapter=\"windows\"), not {adapter}"
    program_path = Path(program).expanduser().resolve()
    if not program_path.exists():
        return f"Error: {program_path} does not exist"
    kind = adapter if adapter != "auto" else detect_adapter(program_path)
    working_directory = str(Path(cwd).expanduser().resolve()) if cwd else str(program_path if program_path.is_dir() else program_path.parent)

    try:
        if kind == "gdb":
            active = await replace_session("gdb")
            arguments = {"program": str(program_path), "args": args or [], "cwd": working_directory}
            if env:
                arguments["env"] = env
        else:
            mode = go_mode or ("exec" if kind == "go-exec" else "debug")
            # Delve runs `go build` in its own working directory, so start it inside the module.
            package_directory = program_path if program_path.is_dir() else program_path.parent
            active = await replace_session("go", str(package_directory))
            arguments = {
                "mode": mode, "program": str(program_path), "args": args or [],
                "cwd": working_directory, "outputMode": "remote", "stopOnEntry": False,
            }
            if env:
                arguments["env"] = env
            if build_flags:
                arguments["buildFlags"] = build_flags
            if mode != "exec":
                arguments["output"] = os.path.join(tempfile.gettempdir(), f"dap-mcp-debug-{os.getpid()}")
        return await configure_and_start(active, "launch", arguments, stop_on_entry, timeout)
    except DapError as error:
        output = tail(session.new_output()) if session else ""
        return f"Error: {error}" + (f"\n\nAdapter output:\n{output}" if output.strip() else "")


@mcp.tool()
async def debug_attach(pid: int, adapter: str = "gdb", program: str | None = None, source_map: dict[str, str] | None = None,
                       host: str | None = None) -> str:
    """Attach to a running process and pause it. adapter: "gdb" (C/C++/Rust), "go", or "windows"
    (a process in a Windows VM; pid is the Windows pid, program its optional C:/... path,
    source_map and host as for debug_launch; giving host implies "windows"). The attached
    program's stdout is not captured.

    Note: kernel.yama.ptrace_scope=1 on this machine, so attaching to a process that is not
    a child of the debugger needs `sudo sysctl kernel.yama.ptrace_scope=0` first.
    """
    try:
        if adapter in WINDOWS_ADAPTER_NAMES or host:
            arguments = {"pid": pid, "preRunCommands": LOAD_NEIGHBOUR_PDBS, "postRunCommands": LOAD_NEIGHBOUR_PDBS}
            if program:
                arguments["program"] = str(PureWindowsPath(program))
            active = await replace_session("windows", host=host)
            active.path_map = windows_path_map(source_map)
            report = await configure_and_start(active, "attach", arguments, False, 30)
            # Symbols may only have been loaded after attaching; re-resolve source breakpoints.
            for path in list(source_breakpoints):
                await push_source_breakpoints(active, path)
            return report
        active = await replace_session("gdb" if adapter == "gdb" else "go")
        if active.adapter == "gdb":
            arguments = {"pid": pid}
            if program:
                arguments["program"] = str(Path(program).expanduser().resolve())
        else:
            arguments = {"mode": "local", "processId": pid}
        return await configure_and_start(active, "attach", arguments, False, 30)
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_breakpoint_set(
    file: str | None = None,
    line: int | None = None,
    function: str | None = None,
    condition: str | None = None,
    hit_condition: str | None = None,
    log_message: str | None = None,
) -> str:
    """Add a breakpoint. Works before launch (applied on start) or during a session.

    Either file+line, or function (e.g. "parse_header", "ns::Class::method", "main.handleRequest").
    condition: expression in the target language, e.g. "count > 10" or "name == \"bob\"" (Go).
    hit_condition: break only on the Nth hit, e.g. "5".
    log_message: logpoint — print instead of stopping; {expr} is interpolated.
    """
    try:
        options = {"condition": condition, "hitCondition": hit_condition, "logMessage": log_message}
        if function:
            function_breakpoints[function] = {key: value for key, value in options.items() if key != "logMessage"}
            if session and not session.client.closed:
                await push_function_breakpoints(session)
            return f"Function breakpoint {function}: {format_breakpoint_status(breakpoint_status.get(function))}"
        if not file or not line:
            return "Error: give file+line or function"
        path = str(Path(file).expanduser().resolve())
        source_breakpoints.setdefault(path, {})[line] = options
        if session and not session.client.closed:
            await push_source_breakpoints(session, path)
        return f"Breakpoint {path}:{line}: {format_breakpoint_status(breakpoint_status.get((path, line)))}"
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_breakpoint_remove(file: str | None = None, line: int | None = None, function: str | None = None, all: bool = False) -> str:
    """Remove breakpoints: a file+line, every breakpoint in a file (omit line), a function, or all=True."""
    try:
        active = session if session and not session.client.closed else None
        if all:
            paths = list(source_breakpoints)
            source_breakpoints.clear()
            function_breakpoints.clear()
            breakpoint_status.clear()
            if active:
                for path in paths:
                    await push_source_breakpoints(active, path)
                await push_function_breakpoints(active)
            return "All breakpoints removed."
        if function:
            function_breakpoints.pop(function, None)
            breakpoint_status.pop(function, None)
            if active:
                await push_function_breakpoints(active)
            return f"Removed function breakpoint {function}."
        if not file:
            return "Error: give file (and optionally line), function, or all=True"
        path = str(Path(file).expanduser().resolve())
        if line is None:
            source_breakpoints[path] = {}
        else:
            source_breakpoints.get(path, {}).pop(line, None)
            breakpoint_status.pop((path, line), None)
        if active:
            await push_source_breakpoints(active, path)
        if not source_breakpoints.get(path):
            source_breakpoints.pop(path, None)
        return f"Removed breakpoint(s) in {path}" + (f" at line {line}." if line else ".")
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_breakpoint_list() -> str:
    """List all breakpoints with their verified status."""
    lines = []
    for path, by_line in source_breakpoints.items():
        for line, options in sorted(by_line.items()):
            extras = ", ".join(f"{key}={value!r}" for key, value in options.items() if value)
            lines.append(f"{path}:{line} {extras} — {format_breakpoint_status(breakpoint_status.get((path, line)))}")
    for name, options in function_breakpoints.items():
        extras = ", ".join(f"{key}={value!r}" for key, value in options.items() if value)
        lines.append(f"function {name} {extras} — {format_breakpoint_status(breakpoint_status.get(name))}")
    return "\n".join(lines) or "No breakpoints."


@mcp.tool()
async def debug_continue(timeout: float = 30) -> str:
    """Continue execution (F5) until the next breakpoint, exception, or exit. Waits up to timeout seconds."""
    try:
        active = require_stopped()
        return await resume(active, "continue", {"threadId": active.stopped_thread_id}, timeout)
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_step(kind: str = "over", count: int = 1, instruction: bool = False, timeout: float = 30) -> str:
    """Step: kind="over" (F10), "into" (F11), or "out" (Shift+F11). count repeats the step.
    instruction=True steps by machine instruction instead of source line."""
    commands = {"over": "next", "into": "stepIn", "out": "stepOut"}
    if kind not in commands:
        return 'Error: kind must be "over", "into" or "out"'
    try:
        report = ""
        for _ in range(max(1, count)):
            active = require_stopped()
            arguments = {"threadId": active.stopped_thread_id}
            if instruction:
                arguments["granularity"] = "instruction"
            report = await resume(active, commands[kind], arguments, timeout)
            if active.state != "stopped":
                break
        return report
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_run_to(file: str, line: int, timeout: float = 30) -> str:
    """Run to a source line (VS Code "Run to Cursor") using a temporary breakpoint."""
    try:
        active = require_stopped()
        path = str(Path(file).expanduser().resolve())
        existing = source_breakpoints.get(path, {}).get(line)
        source_breakpoints.setdefault(path, {})[line] = existing or {}
        await push_source_breakpoints(active, path)
        try:
            return await resume(active, "continue", {"threadId": active.stopped_thread_id}, timeout)
        finally:
            if existing is None:
                source_breakpoints[path].pop(line, None)
                breakpoint_status.pop((path, line), None)
                if not active.client.closed:
                    await push_source_breakpoints(active, path)
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_wait(timeout: float = 30) -> str:
    """Keep waiting for a running program to stop or exit (after a continue/step that timed out)."""
    try:
        active = require_session()
        if active.state != "running":
            return f"Program is {active.state}."
        event = await active.client.wait_for_event({"stopped", "exited", "terminated"}, active.resume_cursor, timeout)
        return await describe_stop(active, event, timeout)
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_pause() -> str:
    """Break into a running program (F6)."""
    try:
        active = require_session()
        if active.state != "running":
            return f"Program is {active.state}, not running."
        threads = (await active.client.request("threads")).get("threads", [])
        await active.client.request("pause", {"threadId": threads[0]["id"] if threads else 1})
        event = await active.client.wait_for_event({"stopped", "exited", "terminated"}, active.resume_cursor, 10)
        return await describe_stop(active, event, 10)
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_stack(levels: int = 30, thread_id: int | None = None) -> str:
    """Show the call stack of the stopped thread (or a given thread). Frame numbers (#N) are what
    debug_variables / debug_evaluate take as frame_index."""
    try:
        active = require_stopped()
        frames = await fetch_stack(active, thread_id or active.stopped_thread_id, levels)
        return "\n".join(format_frame(index, frame) for index, frame in enumerate(frames)) or "(empty stack)"
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_threads() -> str:
    """List threads (goroutines for Go). * marks the thread that stopped."""
    try:
        active = require_session()
        threads = (await active.client.request("threads")).get("threads", [])
        return "\n".join(
            f"{'*' if thread['id'] == active.stopped_thread_id else ' '} {thread['id']}: {thread.get('name', '')}"
            for thread in threads
        ) or "(no threads)"
    except DapError as error:
        return f"Error: {error}"


async def render_variables(active: Session, reference: int, depth: int, indent: int, rendered: list[str]):
    body = await active.client.request("variables", {"variablesReference": reference, "count": MAX_CHILDREN})
    variables = body.get("variables", [])
    for variable in variables[:MAX_CHILDREN]:
        type_text = f" ({variable['type']})" if variable.get("type") else ""
        child = variable.get("variablesReference", 0)
        expandable = f"  [ref {child}]" if child and depth <= 0 else ""
        rendered.append(f"{'  ' * indent}{variable.get('name')}{type_text} = {truncate(variable.get('value', ''))}{expandable}")
        if child and depth > 0:
            await render_variables(active, child, depth - 1, indent + 1, rendered)
    if len(variables) > MAX_CHILDREN:
        rendered.append(f"{'  ' * indent}… {len(variables) - MAX_CHILDREN} more")


@mcp.tool()
async def debug_variables(frame_index: int = 0, depth: int = 1, reference: int | None = None, include_registers: bool = False, thread_id: int | None = None) -> str:
    """Show local variables and arguments of a stack frame (the VS Code Variables pane).

    depth: how many levels of structs/arrays/containers to expand (0 = top-level only).
    reference: expand one specific item shown as [ref N] instead of listing a frame.
    """
    try:
        active = require_stopped()
        rendered: list[str] = []
        if reference is not None:
            await render_variables(active, reference, depth, 0, rendered)
            return "\n".join(rendered) or "(no children)"
        _, frame = await resolve_frame(active, frame_index, thread_id)
        scopes = (await active.client.request("scopes", {"frameId": frame["id"]})).get("scopes", [])
        rendered.append(format_frame(frame_index, frame))
        for scope in scopes:
            if "register" in scope.get("name", "").lower() and not include_registers:
                continue
            rendered.append(f"── {scope.get('name')} ──")
            await render_variables(active, scope["variablesReference"], depth, 1, rendered)
        return "\n".join(rendered)
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_evaluate(expression: str, frame_index: int = 0, raw_command: bool = False, thread_id: int | None = None) -> str:
    """Evaluate an expression in a stack frame (the Watch / Debug Console).

    Expressions use the target language: `vec.size()`, `*node->next`, `arr[3]`, `m["key"]`.
    raw_command=True sends it as a debugger console command instead:
      gdb:  any gdb command, e.g. "info registers rip", "x/16xb buf", "watch counter",
            "ptype struct foo", "info sharedlibrary", "p/x flags", "disassemble /s"
      Delve: prefix with "dlv ", e.g. "dlv goroutines", "dlv config"
      Windows (lldb): any lldb command, e.g. "register read rip", "memory read -c 16 buf",
            "image list", "watchpoint set variable counter", "disassemble -f"
    """
    try:
        active = require_session()
        if raw_command and active.adapter == "windows" and not expression.startswith("`"):
            expression = "`" + expression  # lldb-dap: a leading backtick forces a command
        arguments = {"expression": expression, "context": "repl" if raw_command else "watch"}
        if active.state == "stopped":
            _, frame = await resolve_frame(active, frame_index, thread_id)
            arguments["frameId"] = frame["id"]
        body = await active.client.request("evaluate", arguments)
        result = body.get("result", "").rstrip()
        type_text = f" ({body['type']})" if body.get("type") else ""
        child = body.get("variablesReference", 0)
        expandable = f"  [ref {child} — expand with debug_variables(reference={child})]" if child else ""
        return f"{result}{type_text}{expandable}" if result else "(no output)"
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_output(characters: int = 8000) -> str:
    """Show the program's stdout/stderr (the tail, up to `characters`) captured so far."""
    try:
        active = require_session()
        return tail("".join(active.client.output), characters) or "(no output yet)"
    except DapError as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_send_input(text: str, newline: bool = True) -> str:
    """Write to the program's stdin (gdb: the program's own pty; Windows: the stdin pipe lldb
    launched it with, so not for attached processes; needs Python in the VM). Not supported for Go.
    There is no way to send end-of-file on Windows."""
    try:
        active = require_session()
        if active.adapter == "windows":
            data = text + ("\n" if newline else "")
            # SBProcess.PutSTDIN writes to the stdin pipe lldb created for the launched program.
            command = f"`script _ = lldb.process.PutSTDIN({data!r})"
            await active.client.request("evaluate", {"expression": command, "context": "repl"})
            return "Sent."
        if active.terminal_master is None:
            return "Error: stdin input is only supported for gdb and Windows sessions"
        os.write(active.terminal_master, (text + ("\n" if newline else "")).encode())
        return "Sent."
    except (DapError, OSError) as error:
        return f"Error: {error}"


@mcp.tool()
async def debug_status() -> str:
    """Show the current session state."""
    if session is None:
        return "No session."
    state = session.state if not session.client.closed else "adapter exited"
    extra = f", exit code {session.exit_code}" if session.exit_code is not None else ""
    thread = f", stopped thread {session.stopped_thread_id}" if session.state == "stopped" else ""
    where = f" in {session.host} ({session.adapter_path or 'lldb-dap'})" if session.host else ""
    return f"Adapter: {session.adapter}{where}; state: {state}{thread}{extra}"


@mcp.tool()
async def debug_terminate() -> str:
    """Stop debugging (Shift+F5): kill the program and the debug adapter. Breakpoints are kept."""
    global session
    if session is None:
        return "No session."
    output = tail(session.new_output())
    await session.close()
    session = None
    return "Session terminated." + (f"\n\nUnseen program output:\n{output}" if output else "")


class DeployError(Exception):
    pass


def run_on_host(alias: str, script: str, timeout: float = 300) -> str:
    """Run a PowerShell script over ssh and return its stdout (minus PowerShell's CLIXML noise)."""
    # exit 0: otherwise a harmless non-terminating error (e.g. removing a missing file) fails the call.
    encoded = base64.b64encode(f"$ProgressPreference = 'SilentlyContinue'\n{script}\nexit 0".encode("utf-16-le")).decode()
    result = subprocess.run(["ssh", *SSH_OPTIONS, alias, f"powershell -NoProfile -EncodedCommand {encoded}"],
                            capture_output=True, text=True, timeout=timeout)
    output = "\n".join(line for line in result.stdout.splitlines() if not line.startswith(("#< CLIXML", "<Objs")))
    if result.returncode != 0:
        raise DeployError(f"ssh {alias} failed ({result.returncode}): {result.stderr.strip() or output.strip()}")
    return output.strip()


def build_windows_bundle(source: str, refresh: bool) -> Path:
    """lldb-dap, liblldb.dll, lldb-server and lldb's Python package from source's LLVM install, plus the
    embeddable Python that liblldb.dll needs (it links python3.dll), packed as one .tgz."""
    archive = WINDOWS_BUNDLE_CACHE / "windows-bundle.tgz"
    if archive.exists() and not refresh:
        return archive
    staging = WINDOWS_BUNDLE_CACHE / "windows-bundle"
    shutil.rmtree(staging, ignore_errors=True)
    (staging / "llvm" / "bin").mkdir(parents=True)
    (staging / "llvm" / "lib").mkdir()
    print(f"copying lldb-dap from {source}:{WINDOWS_LLVM_INSTALL}")
    # lldb on Windows debugs through lldb-server (gdb-remote), found beside liblldb.dll.
    binaries = [f"{source}:{WINDOWS_LLVM_INSTALL}/bin/{name}"
                for name in ("lldb-dap.exe", "liblldb.dll", "lldb-server.exe", "lldb-argdumper.exe")]
    subprocess.run(["scp", "-q", *SSH_OPTIONS, *binaries, str(staging / "llvm" / "bin")], check=True)
    # lldb finds its Python package at <liblldb.dll>\..\..\lib\site-packages\lldb.
    subprocess.run(["scp", "-q", "-r", *SSH_OPTIONS, f"{source}:{WINDOWS_LLVM_INSTALL}/lib/site-packages",
                    str(staging / "llvm" / "lib")], check=True)
    print(f"downloading {WINDOWS_PYTHON_EMBED_URL}")
    with urllib.request.urlopen(WINDOWS_PYTHON_EMBED_URL, timeout=120) as response:
        zipfile.ZipFile(io.BytesIO(response.read())).extractall(staging / "python")
    subprocess.run(["tar", "-czf", str(archive), "-C", str(staging), "llvm", "python"], check=True)
    shutil.rmtree(staging)
    return archive


def deploy_windows(alias: str, source: str, force: bool, refresh: bool):
    for name in (alias, source):
        check_ssh_alias(name)
    deployed = f"{WINDOWS_DEPLOY_DIRECTORY}\\llvm\\bin\\lldb-dap.exe"
    status = run_on_host(alias, f"""
$command = Get-Command lldb-dap.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if ($command) {{ 'PATH ' + $command.Source }} elseif (Test-Path '{deployed}') {{ 'DEPLOYED {deployed}' }} else {{ 'NONE' }}
""", timeout=60)
    if status.startswith("PATH ") or (status.startswith("DEPLOYED ") and not force):
        print(f"{alias} already has lldb-dap: {status.split(' ', 1)[1]} (--force redeploys {deployed})")
        return
    archive = build_windows_bundle(source, refresh)
    remote_archive = f"{WINDOWS_DEPLOY_DIRECTORY}\\windows-bundle.tgz"
    print(f"deploying {archive} ({archive.stat().st_size // 2**20} MiB) to {alias}:{WINDOWS_DEPLOY_DIRECTORY}")
    run_on_host(alias, f"""
New-Item -ItemType Directory -Force '{WINDOWS_DEPLOY_DIRECTORY}' | Out-Null
Remove-Item -Recurse -Force '{WINDOWS_DEPLOY_DIRECTORY}\\llvm','{WINDOWS_DEPLOY_DIRECTORY}\\python' -ErrorAction SilentlyContinue
""", timeout=120)
    subprocess.run(["scp", "-q", *SSH_OPTIONS, str(archive), f"{alias}:{remote_archive.replace(chr(92), '/')}"], check=True)
    version = run_on_host(alias, f"""
$ErrorActionPreference = 'Stop'
& tar.exe -xzf '{remote_archive}' -C '{WINDOWS_DEPLOY_DIRECTORY}'
Remove-Item '{remote_archive}'
$env:PATH = '{WINDOWS_DEPLOY_DIRECTORY}\\python;' + $env:PATH
(& '{deployed}' --help 2>&1 | Select-Object -First 1) -join ''
""")
    if "LLDB DAP" not in version:
        raise DeployError(f"lldb-dap in {alias} does not run: {version}")
    print(f"{alias}: lldb-dap deployed to {deployed}")


def main_cli(arguments: list[str]):
    parser = argparse.ArgumentParser(prog="server.py", description="dap-mcp: without arguments, the MCP server (stdio).")
    commands = parser.add_subparsers(dest="command", required=True)
    deploy = commands.add_parser("deploy", help=f"install lldb-dap and Python in a Windows VM under {WINDOWS_DEPLOY_DIRECTORY}")
    deploy.add_argument("hosts", nargs="+", help="ssh aliases, e.g. srv-1 srv-2")
    deploy.add_argument("--from", dest="source", default=WINDOWS_SSH_ALIAS,
                        help=f"VM with LLVM installed to copy lldb-dap from (default {WINDOWS_SSH_ALIAS})")
    deploy.add_argument("--force", action="store_true", help="redeploy over an earlier deploy")
    deploy.add_argument("--refresh", action="store_true", help=f"rebuild the cached bundle in {WINDOWS_BUNDLE_CACHE}")
    options = parser.parse_args(arguments)
    WINDOWS_BUNDLE_CACHE.mkdir(parents=True, exist_ok=True)
    try:
        for index, host in enumerate(options.hosts):
            deploy_windows(host, options.source, options.force, options.refresh and index == 0)
    except (DeployError, DapError, subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
        sys.exit(f"deploy failed: {error}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main_cli(sys.argv[1:])
    else:
        mcp.run()
