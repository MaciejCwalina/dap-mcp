import asyncio, os, subprocess, sys
sys.path.insert(0, ".")
import server as s

# Run everything, or only the adapters named on the command line: gdb go windows.
# "windows" uses the default VM; "windows:srv-1" runs the Windows part in that VM (repeatable).
selected = set(sys.argv[1:]) or {"gdb", "go", "windows"}
windows_hosts = [name.partition(":")[2] or s.WINDOWS_SSH_ALIAS for name in sorted(selected) if name.partition(":")[0] == "windows"]
failures: list[str] = []

async def show(title, coro):
    print(f"\n===== {title}"); text = await coro; print(text); return text

def expect(title: str, text: str, *needles: str):
    for needle in needles:
        if needle not in text:
            failures.append(f"{title}: expected {needle!r}")
            print(f"!!!!! FAIL {title}: expected {needle!r}")

async def gdb_test():
    cpp = "examples/cpp/main.cpp"
    await show("bp", s.debug_breakpoint_set(file=cpp, line=14))
    await show("launch", s.debug_launch("examples/cpp/orders", timeout=10))
    await show("input", s.debug_send_input("bob"))
    await show("wait", s.debug_wait(10))
    await show("vars", s.debug_variables(depth=2))
    await show("eval", s.debug_evaluate("order.item_prices.size()"))
    await show("raw", s.debug_evaluate("info frame", raw_command=True))
    await show("cond", s.debug_breakpoint_set(file=cpp, line=14, condition="index == 2"))
    await show("continue", s.debug_continue(10))
    await show("step out", s.debug_step("out"))
    await show("stack", s.debug_stack())
    await show("list", s.debug_breakpoint_list())
    await show("remove", s.debug_breakpoint_remove(all=True))
    await show("continue", s.debug_continue(10))
    await show("term", s.debug_terminate())

async def go_test():
    go = "examples/go/main.go"
    await show("go bp", s.debug_breakpoint_set(file=go, line=13, condition="index == 1"))
    await show("go launch", s.debug_launch("examples/go", timeout=60))
    await show("go vars", s.debug_variables(depth=2))
    await show("go eval", s.debug_evaluate("order.ItemPrices[index]"))
    await show("go step", s.debug_step("over", count=2))
    await show("go frame1", s.debug_variables(frame_index=1, depth=0))
    await show("go threads", s.debug_threads())
    await show("go raw", s.debug_evaluate("dlv help", raw_command=True))
    await s.debug_breakpoint_remove(all=True)
    await show("go continue", s.debug_continue(10))
    await show("go term", s.debug_terminate())

WINDOWS_DIRECTORY = "C:/cocoon-dev/dap-mcp/smoke"
MINGW_CLANG = "/opt/llvm-mingw/bin/x86_64-w64-mingw32-clang"

def windows_skip_reason(host: str) -> str | None:
    if not os.path.exists(MINGW_CLANG):
        return f"{MINGW_CLANG} not found"
    probe = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, "exit 0"],
                           capture_output=True, text=True, timeout=30)
    return None if probe.returncode == 0 else f"ssh {host} not reachable: {probe.stderr.strip()}"

def vm(host: str, command: str) -> str:
    return subprocess.run(["ssh", "-o", "BatchMode=yes", host, command],
                          capture_output=True, text=True, timeout=60).stdout

def check_vm_clean(host: str, title: str):
    leftovers = vm(host, f"Get-Process lldb-dap,scores -ErrorAction SilentlyContinue | ForEach-Object {{ 'process ' + $_.ProcessName }}; "
                   f"Get-NetTCPConnection -LocalPort {s.WINDOWS_PORT} -State Listen -ErrorAction SilentlyContinue | ForEach-Object {{ 'listening ' + $_.OwningProcess }}")
    print(f"\n===== {title}\n{leftovers.strip() or 'nothing left in ' + host}")
    if leftovers.strip():
        failures.append(f"{title}: {leftovers.strip()}")

async def windows_test(host: str):
    reason = windows_skip_reason(host)
    if reason:
        print(f"\n===== windows {host}: SKIPPED ({reason})")
        return
    source = os.path.abspath("examples/windows/scores.c")
    output_directory = os.path.abspath("examples/windows")
    subprocess.run([MINGW_CLANG, "-g", "-gcodeview", "-O0", source, "-o", f"{output_directory}/scores.exe",
                    f"-Wl,--pdb={output_directory}/scores.pdb"], check=True)
    vm(host, f"New-Item -ItemType Directory -Force {WINDOWS_DIRECTORY} | Out-Null")
    subprocess.run(["scp", "-q", f"{output_directory}/scores.exe", f"{output_directory}/scores.pdb",
                    f"{host}:{WINDOWS_DIRECTORY}/"], check=True)
    program = f"{WINDOWS_DIRECTORY}/scores.exe"
    source_lines = open(source).read().splitlines()
    loop_body = source_lines.index("        total += player->scores[index];") + 1
    loop_head = loop_body - 1

    # Launch: breakpoint by host source path, stdin, locals, evaluate, step, exit code.
    await s.debug_breakpoint_remove(all=True)
    text = await show("win bp", s.debug_breakpoint_set(file=source, line=loop_body))
    text = await show("win launch", s.debug_launch(program, adapter="windows", timeout=10, host=host))
    expect("win launch", text, "name? ")
    text = await show("win status", s.debug_status())
    expect("win status", text, f"in {host} (")
    text = await show("win bp list", s.debug_breakpoint_list())
    expect("win bp list", text, f"verified at line {loop_body}")
    await show("win input", s.debug_send_input("carol"))
    text = await show("win wait", s.debug_wait(15))
    expect("win wait", text, "Stopped: breakpoint", f"scores.c:{loop_body} in sum_scores", "#1 main")
    text = await show("win vars", s.debug_variables(depth=2))
    expect("win vars", text, '"alice"', "[1] (int) = 20", "total (int) = 0")
    text = await show("win eval", s.debug_evaluate("player->scores[1] * 2"))
    expect("win eval", text, "40")
    text = await show("win raw", s.debug_evaluate("register read rip", raw_command=True))
    expect("win raw", text, "rip = ")
    text = await show("win step", s.debug_step("over"))
    expect("win step", text, "Stopped: step", f"scores.c:{loop_head}")
    text = await show("win cond", s.debug_breakpoint_set(file=source, line=loop_body, condition="player->scores[0] == 5"))
    text = await show("win continue", s.debug_continue(15))
    expect("win continue", text, f"scores.c:{loop_body}")
    text = await show("win cond eval", s.debug_evaluate("player->name"))
    expect("win cond eval", text, '"bob"')
    await s.debug_breakpoint_remove(all=True)
    text = await show("win continue to exit", s.debug_continue(15))
    expect("win continue to exit", text, "Program exited (exit code 4)", "bob: 15", "hello carol, best 60")
    text = await show("win output", s.debug_output())
    # Not "alice: 60": lldb on Windows can drop the first bytes the program writes while it
    # auto-resumes after a false breakpoint condition (here that line comes out as "ice: 60").
    expect("win output", text, "name? ", ": 60", "bob: 15", "hello carol, best 60")
    await show("win term", s.debug_terminate())
    check_vm_clean(host, f"win cleanup after launch in {host}")

    # Attach to a process started outside the debugger; the ssh session holding it ends with stdin.
    holder = await asyncio.create_subprocess_exec(
        "ssh", "-T", "-o", "BatchMode=yes", host,
        f"$process = Start-Process {program} -ArgumentList '--wait' -PassThru -WindowStyle Hidden; "
        "[Console]::Out.WriteLine('PID ' + $process.Id); [Console]::Out.Flush(); $input | Out-Null; "
        "Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        line = ""
        while not line.startswith("PID "):
            line = (await asyncio.wait_for(holder.stdout.readline(), 30)).decode().strip()
        pid = int(line.split()[1])
        await s.debug_breakpoint_set(file=source, line=loop_body)
        text = await show("win attach", s.debug_attach(pid, program=program, host=host))
        expect("win attach", text, "Stopped")
        text = await show("win attach bp list", s.debug_breakpoint_list())
        expect("win attach bp list", text, f"verified at line {loop_body}")
        await show("win attach release", s.debug_evaluate("keep_waiting = 0", raw_command=False))
        text = await show("win attach continue", s.debug_continue(15))
        if "Stopped: breakpoint" not in text:
            # The stop after attaching can be in a thread other than main's; continue once more.
            text = await show("win attach continue again", s.debug_continue(15))
        expect("win attach continue", text, f"scores.c:{loop_body} in sum_scores")
        await s.debug_breakpoint_remove(all=True)
        text = await show("win attach continue to exit", s.debug_continue(15))
        expect("win attach continue to exit", text, "exit code 4")
        await show("win attach term", s.debug_terminate())
    finally:
        holder.stdin.close()
        await asyncio.wait_for(holder.wait(), 30)
    check_vm_clean(host, f"win cleanup after attach in {host}")

async def main():
    if "gdb" in selected:
        await gdb_test()
    if "go" in selected:
        await go_test()
    for host in windows_hosts:
        await windows_test(host)
    print("\n===== result: " + ("FAILED\n" + "\n".join(failures) if failures else "ok"))
    sys.exit(1 if failures else 0)

asyncio.run(main())
