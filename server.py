#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp>=2.2,<3"]
# ///
"""MCP server that gives Claude a VS Code-style debugger.

It speaks the Debug Adapter Protocol (the same protocol VS Code uses) to:
  - gdb -i dap   for C, C++, Rust and anything else gdb understands
  - dlv dap      for Go

One debug session at a time. Breakpoints persist across sessions, like in an editor.
"""

import asyncio
import json
import os
import re
import shutil
import signal
import tempfile
import termios
from pathlib import Path

from mcp.server.mcpserver import MCPServer

SOURCE_CONTEXT_LINES = 5
MAX_CHILDREN = 100
MAX_VALUE_LENGTH = 400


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
    def __init__(self, adapter: str, client: DapClient, process, extra_cleanup=None):
        self.adapter = adapter
        self.client = client
        self.process = process
        self.extra_cleanup = extra_cleanup or []
        self.capabilities: dict = {}
        self.state = "starting"
        self.stopped_thread_id: int | None = None
        self.resume_cursor = 0
        self.output_cursor = 0
        self.exit_code = None
        self.terminal_master: int | None = None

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
        "Interactive debugger for C, C++, Rust (gdb) and Go (Delve), driven over the Debug Adapter Protocol "
        "like VS Code. Prefer it over reasoning from source when behaviour is unclear: set breakpoints, launch, "
        "step, inspect variables and evaluate expressions. Build C/C++ with -g -O0 first."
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


async def start_adapter(adapter: str, working_directory: str | None = None) -> Session:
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
        "source": {"path": path, "name": Path(path).name},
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
    return body.get("stackFrames", [])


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
    initialized_task = asyncio.create_task(client.wait_for_event({"initialized"}, 0, timeout))
    done, _ = await asyncio.wait({start_future, initialized_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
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
    DapClient.check(request, await asyncio.wait_for(start_future, timeout))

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


async def replace_session(adapter: str, working_directory: str | None = None) -> Session:
    global session
    if session is not None:
        await session.close()
        session = None
    session = await start_adapter(adapter, working_directory)
    return session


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
    timeout: float = 60,
) -> str:
    """Start debugging a program (like pressing F5 in VS Code). Replaces any running session.

    program: C/C++/Rust: path to an executable built with debug info (-g, ideally -O0).
             Go: a package directory, a main .go file, or a Go binary.
    adapter: "auto" (default; picks Delve for Go, gdb otherwise), "gdb", or "go".
    go_mode: Go only — "debug" (build & run package, default for dirs/.go), "test" (debug the
             package's tests; pass args like ["-test.run", "TestName"]), or "exec" (prebuilt binary).
    build_flags: Go only, e.g. "-tags=integration".
    stop_on_entry: break at main() (main.main for Go).
    Existing breakpoints are applied before the program starts. Returns where it stopped
    (with source context and call stack) or that it exited, plus program output.
    """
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
async def debug_attach(pid: int, adapter: str = "gdb", program: str | None = None) -> str:
    """Attach to a running process and pause it. adapter: "gdb" (C/C++/Rust) or "go".

    Note: kernel.yama.ptrace_scope=1 on this machine, so attaching to a process that is not
    a child of the debugger needs `sudo sysctl kernel.yama.ptrace_scope=0` first.
    """
    try:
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
    """
    try:
        active = require_session()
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
    """Write to the program's stdin (C/C++ via gdb only; the program runs on its own pty)."""
    try:
        active = require_session()
        if active.terminal_master is None:
            return "Error: stdin input is only supported for gdb sessions"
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
    return f"Adapter: {session.adapter}; state: {state}{thread}{extra}"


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


if __name__ == "__main__":
    mcp.run()
