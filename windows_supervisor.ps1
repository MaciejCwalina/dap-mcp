# Runs in the Windows VM for the lifetime of one dap-mcp "windows" session.
#
# server.py starts it over `ssh <alias>` as
#     $input | & ([scriptblock]::Create(<this file>)) <listen host> <port> <deploy directory>
# because the SSH login shell (PowerShell) owns stdin and only hands it on as $input;
# a nested powershell.exe or [Console]::In never sees what the client writes.
#
# lldb-dap is the one on PATH (an LLVM install, as in win11-dev) or else the copy that
# `server.py deploy <alias>` put in <deploy directory>\llvm\bin, with its Python in
# <deploy directory>\python. Neither present: it replies DAPMCP-MISSING and exits.
#
# It starts lldb-dap listening on TCP and puts it in a kill-on-close job object, so lldb-dap
# and the debuggee die with this script even when the SSH session is dropped. It then reads
# commands, one per line, until stdin closes:
#     QUIT   kill lldb-dap and the debuggee, then exit
# Replies on stdout start with DAPMCP-; anything else (e.g. #< CLIXML) is noise.
# Lines starting with # are stripped by server.py before sending, to keep the command short.
param([string] $listenHost, [int] $port, [string] $deployDirectory)

begin {
    $ErrorActionPreference = 'Stop'
    # An older server.py passes no deploy directory; fall back to its fixed location.
    if (-not $deployDirectory) { $deployDirectory = 'C:\cocoon-dev\dap-mcp' }
    $ProgressPreference = 'SilentlyContinue'

    function Report([string] $message) {
        [Console]::Out.WriteLine($message)
        [Console]::Out.Flush()
    }

    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class DapMcpJob {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr job, int informationClass, IntPtr information, uint length);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

    // JobObjectExtendedLimitInformation (9) with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000).
    public static IntPtr CreateKillOnClose() {
        IntPtr job = CreateJobObject(IntPtr.Zero, null);
        int size = IntPtr.Size == 8 ? 144 : 112;
        IntPtr information = Marshal.AllocHGlobal(size);
        for (int offset = 0; offset < size; offset++) { Marshal.WriteByte(information, offset, 0); }
        Marshal.WriteInt32(information, 16, 0x2000);
        bool configured = SetInformationJobObject(job, 9, information, (uint)size);
        Marshal.FreeHGlobal(information);
        if (!configured) { throw new Exception("SetInformationJobObject failed: " + Marshal.GetLastWin32Error()); }
        return job;
    }

    public static bool Assign(IntPtr job, IntPtr process) { return AssignProcessToJobObject(job, process); }
}
'@

    $adapter = $null
    $running = $false

    function Stop-Adapter {
        if ($adapter -and -not $adapter.HasExited) {
            # /T also kills the debuggee, which lldb-dap started as its child.
            & taskkill.exe /T /F /PID $adapter.Id 2>&1 | Out-Null
            $adapter.WaitForExit(5000) | Out-Null
        }
        Set-Variable -Name running -Value $false -Scope 1
        Report 'DAPMCP-STOPPED'
    }

    # Returns the lldb-dap.exe to run, or $null after reporting DAPMCP-MISSING.
    function Find-Adapter {
        $command = Get-Command lldb-dap.exe -ErrorAction SilentlyContinue | Select-Object -First 1
        $adapterPath = if ($command) { $command.Source } else { $null }
        $deployedPath = Join-Path $deployDirectory 'llvm\bin\lldb-dap.exe'
        if (-not $adapterPath -and (Test-Path $deployedPath)) {
            $adapterPath = $deployedPath
            $pythonDirectory = Join-Path $deployDirectory 'python'
            if (Test-Path (Join-Path $pythonDirectory 'python3.dll')) { $env:PATH = "$pythonDirectory;$env:PATH" }
        }
        if (-not $adapterPath) {
            Report "DAPMCP-MISSING lldb-dap.exe is neither on PATH nor in $deployedPath"
            return $null
        }
        # liblldb.dll needs python3.dll; without it lldb-dap dies before it can say why.
        $searchDirectories = @(Split-Path $adapterPath) + ($env:PATH -split ';' | Where-Object { $_ })
        if (-not ($searchDirectories | Where-Object { Test-Path (Join-Path $_ 'python3.dll') } | Select-Object -First 1)) {
            Report "DAPMCP-MISSING python3.dll (needed by lldb-dap at $adapterPath) is not on PATH"
            return $null
        }
        return $adapterPath
    }

    function Start-Adapter {
        $adapterPath = Find-Adapter
        if (-not $adapterPath) { return $false }
        $listener = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($listener) {
            $owner = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
            if ($owner -and $owner.ProcessName -eq 'lldb-dap') {
                # Left over from a session that could not clean up.
                & taskkill.exe /T /F /PID $owner.Id 2>&1 | Out-Null
                $owner.WaitForExit(5000) | Out-Null
                Report "DAPMCP-INFO killed stale lldb-dap (pid $($owner.Id)) on port $port"
            } else {
                Report "DAPMCP-ERROR port $port is in use by $($owner.ProcessName) (pid $($listener.OwningProcess))"
                return $false
            }
        }
        $job = [DapMcpJob]::CreateKillOnClose()
        $logPath = Join-Path $env:TEMP "dapmcp-lldb-dap-$port.log"
        $errorPath = Join-Path $env:TEMP "dapmcp-lldb-dap-$port.err"
        # --connection-timeout: lldb-dap also exits by itself 30 s after its last client leaves.
        $process = Start-Process -FilePath $adapterPath -PassThru -WindowStyle Hidden `
            -ArgumentList @('--connection', "listen://${listenHost}:$port", '--connection-timeout', '30') `
            -RedirectStandardOutput $logPath -RedirectStandardError $errorPath
        Set-Variable -Name adapter -Value $process -Scope 1
        if (-not [DapMcpJob]::Assign($job, $process.Handle)) {
            Report 'DAPMCP-INFO could not put lldb-dap in a job object; it may outlive a dropped SSH session'
        }
        $deadline = (Get-Date).AddSeconds(20)
        while ((Get-Date) -lt $deadline -and -not $process.HasExited) {
            if ((Get-Content -Raw $logPath -ErrorAction SilentlyContinue) -match 'Listening for') {
                Report "DAPMCP-READY $($process.Id) $adapterPath"
                return $true
            }
            Start-Sleep -Milliseconds 100
        }
        $detail = "$(Get-Content -Raw $errorPath -ErrorAction SilentlyContinue) $(Get-Content -Raw $logPath -ErrorAction SilentlyContinue)".Trim()
        Report "DAPMCP-ERROR lldb-dap did not start listening on port ${port}: $detail"
        return $false
    }

    try {
        $running = Start-Adapter
    } catch {
        Report "DAPMCP-ERROR $($_.Exception.Message)"
    }
    if (-not $running) { Stop-Adapter }
}

process {
    if ($running -and [string] $_ -eq 'QUIT') { Stop-Adapter }
}

end {
    if ($running) { Stop-Adapter }
}
