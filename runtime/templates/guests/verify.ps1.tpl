$ErrorActionPreference = 'Stop'
if (-not (Test-Path 'C:\ProgramData\qemu-guests\bootstrap-ready.txt')) { throw 'Bootstrap incomplete' }
if ({{DESKTOP}}) {
    $expected = Get-Content -Raw 'C:\ProgramData\qemu-guests\desktop.json' | ConvertFrom-Json
    $actual = Get-Content -Raw 'C:\ProgramData\qemu-guests\desktop-ready.json' | ConvertFrom-Json
    if ($actual.Width -ne $expected.width -or $actual.Height -ne $expected.height -or $actual.Dpi -ne 96) { throw 'Desktop initialization incomplete' }
}
if ({{GRAPHICAL}} -or {{APPIUM}}) {
    $boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToFileTimeUtc()
    $ready = Get-Content -Raw -LiteralPath 'C:\ProgramData\qemu-guests\session-ready.txt' | ConvertFrom-Json
    if ($ready.boot -ne "$boot" -or $ready.session -le 0) { throw 'Stale interactive session' }
    if ({{GRAPHICAL}}) {
        $user = (Get-CimInstance Win32_ComputerSystem).UserName
        $shell = Get-Process -Name explorer -IncludeUserName |
            Where-Object { $_.SessionId -eq $ready.session -and $_.UserName -eq $user }
        if ($user -ne "$env:COMPUTERNAME\{{USER}}" -or -not $shell) {
            throw 'Expected console user and interactive desktop shell'
        }
    }
}
if ({{APPIUM}}) {
    $client = New-Object System.Net.WebClient
    $client.Proxy = $null
    $status = $client.DownloadString('http://127.0.0.1:4723/status') | ConvertFrom-Json
    if (-not $status.value.ready) { throw 'Appium is not ready in the guest desktop session' }
}
