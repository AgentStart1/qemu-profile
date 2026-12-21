$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\qemu-guests'
if (-not [Environment]::UserInteractive -or [Environment]::UserName -ne '{{USER}}') {
    throw 'Expected interactive desktop user'
}
if ({{DESKTOP}}) {
    & "$root\desktop-setup.ps1"
}
$boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToFileTimeUtc()
$sessionId = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
if ($sessionId -le 0) { throw 'Expected a desktop session' }
@{ boot = "$boot"; session = $sessionId } | ConvertTo-Json -Compress |
    Set-Content -LiteralPath "$root\session-ready.txt" -Encoding ascii
if ({{APPIUM}}) {
    & "$root\appium.ps1"
    exit $LASTEXITCODE
}
