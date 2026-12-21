param($Collector, $Bin)
$ErrorActionPreference = 'Stop'
$state = Join-Path (Split-Path $Bin) 'user''s %h ${UNSET_METRICS_FIXTURE} state'
$stop = Join-Path $state 'stop'

function Get-CimInstance {
    [pscustomobject]@{
        Name = 'qemu-system-x86_64.exe'
        CommandLine = '-name fixture'
        ProcessId = $PID
        NumberOfLogicalProcessors = 2
        TotalVisibleMemorySize = 4096
        FreePhysicalMemory = 1024
        PercentProcessorTime = 10
    }
}
# Model a wrapper that finished before the collector started.
New-Item -ItemType Directory -Path $state -Force | Out-Null
Set-Content -LiteralPath $stop -Value '0 1'

# Exercise Windows PowerShell's native argument passing without connecting.
Add-Type -OutputAssembly (Join-Path $Bin 'ssh.exe') -OutputType ConsoleApplication -TypeDefinition @'
using System;
using System.IO;
class FakeSsh {
    static int Main(string[] args) {
        string path = Environment.GetEnvironmentVariable("QEMU_METRICS_KNOWN_HOSTS");
        string key = Environment.GetEnvironmentVariable("QEMU_METRICS_IDENTITY");
        if (key != Environment.GetEnvironmentVariable("EXPECTED_KEY") ||
            path != Environment.GetEnvironmentVariable("EXPECTED_HOSTS")) return 1;
        foreach (string option in new[] { "UserKnownHostsFile='${QEMU_METRICS_KNOWN_HOSTS}'",
                                          "IdentityFile='${QEMU_METRICS_IDENTITY}'" }) {
            int index = Array.IndexOf(args, option);
            if (index < 1 || args[index - 1] != "-o") return 1;
        }
        File.WriteAllText(path, "fixture");
        Console.WriteLine("cpu 1 2 3 4 5 6 7 8");
        Console.WriteLine("MemTotal: 4096 kB");
        Console.WriteLine("MemAvailable: 1024 kB");
        return 0;
    }
}
'@
$env:PATH = "$Bin;$env:PATH"
$env:EXPECTED_KEY = (Join-Path $state 'key').Replace('\', '/')
$env:EXPECTED_HOSTS = (Join-Path $state 'metrics/known_hosts').Replace('\', '/')
& $Collector -VmName fixture -SshPort 2299 -SshKeyPath (Join-Path $state 'key') `
    -StopFile $stop -ReportPath (Join-Path $state 'metrics/latest.json')
