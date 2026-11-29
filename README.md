# dap-mcp

MCP server that gives Claude Code a VS Code-style debugger. It speaks the Debug Adapter
Protocol to `gdb -i dap` (C, C++, Rust), `dlv dap` (Go) and `lldb-dap` in a Windows VM
(Windows programs, see below).

Registered at user scope:

    claude mcp add --scope user debugger -- uv run --script ~/Projects/dap-mcp/server.py

| Tool | VS Code equivalent |
|---|---|
| `debug_launch` / `debug_attach` | F5 / Attach to Process (`adapter`: auto, gdb, go, windows) |
| `debug_breakpoint_set` / `_remove` / `_list` | gutter breakpoints, conditional/hit-count/logpoints, function breakpoints |
| `debug_continue`, `debug_step` (over/into/out), `debug_run_to`, `debug_pause`, `debug_wait` | F5, F10, F11, Shift+F11, Run to Cursor, F6 |
| `debug_stack`, `debug_threads`, `debug_variables` | Call Stack, Variables pane |
| `debug_evaluate` (`raw_command=True` for gdb/dlv/lldb commands) | Watch, Debug Console |
| `debug_output`, `debug_send_input` | Terminal (program stdout/stdin; stdin for gdb and launched Windows programs) |
| `debug_terminate`, `debug_status` | Shift+F5 |

Notes
- C/C++: build with `-g -O0`. The program runs on its own pty, so stdin works via `debug_send_input`.
- Go: `program` can be a package dir (`go_mode` debug/test) or a binary (exec).
- `kernel.yama.ptrace_scope=1`: attaching to non-child processes needs it set to 0.
- `smoke_test.py` exercises all adapters against `examples/` (or only the ones named,
  e.g. `... smoke_test.py windows`, or `windows:srv-1` for another VM; repeatable); a Windows
  part is skipped when its VM is not reachable:
  `uv run --with 'mcp>=2.2,<3' python smoke_test.py gdb go windows windows:srv-1`
- Changes to `server.py` or `windows_supervisor.ps1` take effect when the MCP server restarts:
  run `/mcp` in Claude Code, pick `debugger` and reconnect it (or start a new session).

## Windows (remote lldb-dap)

Debugs Windows programs running in a Windows VM (by default the dev VM `win11-dev`, see
`~/Projects/cocoon`) from this Linux host. On `debug_launch` / `debug_attach` with
`adapter="windows"` (or a `host`), the server:

1. opens `ssh <host>` and keeps it open for the whole session. Over it runs
   `windows_supervisor.ps1`, which starts `lldb-dap --connection listen://<host>:<port>` in
   a kill-on-close job object and waits until it listens (a stale lldb-dap on the port is killed);
2. connects to lldb-dap over TCP, like the Delve path does;
3. on `debug_terminate` (or a new launch), disconnects, tells the supervisor to kill lldb-dap and
   the debuggee, and closes SSH. If the SSH session dies instead, the job object still kills both.

The VM needs LLVM for Windows (`lldb-dap.exe` on PATH) and Python (`python3.dll`; lldb needs
it, and stdin input uses it), or the copy `server.py deploy` installs (below).

### Several VMs

`debug_launch` and `debug_attach` take `host`, an ssh alias from `~/.ssh/config` (key auth,
PowerShell login shell), e.g. `host="srv-1"`. Without it the session uses `DAP_MCP_WINDOWS_SSH`
(`win11-dev`). lldb-dap is reached at the alias's `HostName` (resolved with `ssh -G`), on
`DAP_MCP_WINDOWS_PORT`; the VM's firewall must let 192.168.122.0/24 reach that port.
`debug_status` shows the VM and which lldb-dap runs there.

In a VM the supervisor runs the `lldb-dap.exe` on PATH; failing that the one in
`C:\cocoon-dev\dap-mcp\llvm\bin`, with the Python in `C:\cocoon-dev\dap-mcp\python`. With neither,
the session fails with an error naming the deploy command. To install that copy in VMs without
LLVM (the Server Core test VMs):

    uv run --script ~/Projects/dap-mcp/server.py deploy srv-1 srv-2

It copies `lldb-dap.exe`, `liblldb.dll`, `lldb-server.exe` (lldb on Windows debugs through it)
and lldb's Python package from win11-dev's LLVM install (`--from <alias>` for another one), adds
the embeddable Python (`DAP_MCP_PYTHON_EMBED_URL`, default 3.15.2, matching win11-dev; liblldb
only links `python3.dll`), caches the bundle in `~/.cache/dap-mcp/windows-bundle.tgz` (~100 MiB)
and unpacks it in each VM (~250 MB on disk). A VM that already has lldb-dap is left alone;
`--force` redeploys, `--refresh` rebuilds the bundle (e.g. after updating LLVM in win11-dev).
Deployed so far: srv-1, srv-2 (Windows Server 2022 Core).

Sessions of one MCP server are one at a time, but every Claude Code session runs its own server:
two of them debugging in the same VM on the same port kill each other's lldb-dap.

Settings (environment variables of the MCP server):

| Variable | Default |
|---|---|
| `DAP_MCP_WINDOWS_SSH` | `win11-dev` (default `host`: ssh alias, key auth, PowerShell login shell) |
| `DAP_MCP_WINDOWS_HOST` | the default host's `HostName` (192.168.122.50); lldb-dap listens on and is reached at it. Other hosts always use their `HostName` |
| `DAP_MCP_WINDOWS_PORT` | `4711`, in every VM |
| `DAP_MCP_BUNDLE_CACHE` | `~/.cache/dap-mcp` (deploy bundle) |

Build on Linux with llvm-mingw, using absolute source paths, and copy the .exe and .pdb into the VM:

    /opt/llvm-mingw/bin/x86_64-w64-mingw32-clang -g -gcodeview -O0 $PWD/app.c -o app.exe -Wl,--pdb=app.pdb
    scp app.exe app.pdb win11-dev:C:/cocoon-dev/app/

Then:

    debug_breakpoint_set(file="/home/maciej/src/app/app.c", line=42)
    debug_launch(program="C:/cocoon-dev/app/app.exe", adapter="windows", args=["--flag"])
    debug_send_input("some line")
    debug_variables(depth=2); debug_evaluate("player->scores[1] * 2"); debug_step("over")
    debug_evaluate("register read rip", raw_command=True)
    debug_attach(pid=1234, adapter="windows", program="C:/cocoon-dev/app/app.exe")
    debug_launch(program="C:/cocoon-dev/app/app.exe", host="srv-1")

`adapter="auto"` also picks it when `program` is a `C:/...` path or `host` is given. `program` and `cwd` are
paths in the VM (`cwd` defaults to the .exe's folder).

Paths and symbols
- The PDB records the Linux source paths, so breakpoints are set and frames are shown by host
  source path, and the source context in stop reports works.
- lldb only looks for the PDB at the path recorded in the .exe (the Linux one). The server loads
  `<module>.pdb` from beside each loaded module, so keep the .pdb next to the .exe (DLLs too).
- Built somewhere else (e.g. in the VM)? Pass `source_map={"C:\\src\\app": "/home/maciej/src/app"}`
  (recorded prefix to host prefix). The mapping is done by dap-mcp, because lldb's
  `target.source-map` refuses targets that do not exist in the VM.

Input and output
- Program stdout/stderr come through lldb-dap output events (`debug_output`). They are pipes,
  so the C runtime fully buffers stdout: output shows up on `fflush` or at exit unless the
  program calls `setvbuf(stdout, NULL, _IONBF, 0)`.
- `debug_send_input` uses lldb's `SBProcess.PutSTDIN`. It works for launched programs, not
  attached ones, and cannot send end-of-file.
- Known lldb issue: bytes the program writes while lldb stops and resumes it internally (seen
  with a conditional breakpoint whose condition is false; other internal stops may do the same)
  can be lost, e.g. `alice: 60` arrives as `ice: 60`. Output with no such stops is complete.
- An attached process keeps its own console; its output is not captured.

Security: a debugger port is remote code execution in the VM, and lldb-dap listens on 0.0.0.0
whatever address it is given. Keep it reachable only from the libvirt host-only network
(firewall rule "cocoon lldb-dap (libvirt NAT only)": TCP 4711 from 192.168.122.0/24 only, in
win11-dev, srv-1 and srv-2), never from the LAN or the internet. An
SSH tunnel would be the next step if that ever changes. One session per port: a new session
kills any lldb-dap already listening on that port.
