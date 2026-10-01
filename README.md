# dap-mcp

MCP server that gives Claude Code a VS Code-style debugger. It speaks the Debug Adapter
Protocol to `gdb -i dap` (C, C++, Rust) and `dlv dap` (Go).

Registered at user scope:

    claude mcp add --scope user debugger -- uv run --script ~/Projects/dap-mcp/server.py

| Tool | VS Code equivalent |
|---|---|
| `debug_launch` / `debug_attach` | F5 / Attach to Process |
| `debug_breakpoint_set` / `_remove` / `_list` | gutter breakpoints, conditional/hit-count/logpoints, function breakpoints |
| `debug_continue`, `debug_step` (over/into/out), `debug_run_to`, `debug_pause`, `debug_wait` | F5, F10, F11, Shift+F11, Run to Cursor, F6 |
| `debug_stack`, `debug_threads`, `debug_variables` | Call Stack, Variables pane |
| `debug_evaluate` (`raw_command=True` for gdb/dlv commands) | Watch, Debug Console |
| `debug_output`, `debug_send_input` | Terminal (program stdout/stdin) |
| `debug_terminate`, `debug_status` | Shift+F5 |

Notes
- C/C++: build with `-g -O0`. The program runs on its own pty, so stdin works via `debug_send_input`.
- Go: `program` can be a package dir (`go_mode` debug/test) or a binary (exec).
- `kernel.yama.ptrace_scope=1`: attaching to non-child processes needs it set to 0.
- `smoke_test.py` exercises both adapters against `examples/`:
  `uv run --with 'mcp>=2.2,<3' python smoke_test.py`
