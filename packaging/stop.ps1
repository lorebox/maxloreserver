$ErrorActionPreference = 'Stop'
$PidFile = Join-Path $PSScriptRoot 'server.pid'
$Binary = Join-Path $PSScriptRoot 'bin\loreserver.exe'

function Get-LoreInstance {
    if (!(Test-Path -LiteralPath $PidFile)) { return }
    $idText = Get-Content -LiteralPath $PidFile -Raw
    if ($idText -notmatch '^\d+\s*$') { return }
    $instance = Get-Process -Id ([int]$idText) -ErrorAction SilentlyContinue
    if ($instance -and $instance.Path -eq $Binary) { return $instance }
}

if ($MyInvocation.InvocationName -eq '.') { return }
$instance = Get-LoreInstance
if ($instance) {
    # Attach from an isolated helper. Never send Ctrl+C to the caller's console.
    $code = @'
Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public static class LoreConsole {
    [DllImport("kernel32.dll")] public static extern bool FreeConsole();
    [DllImport("kernel32.dll")] public static extern bool AttachConsole(uint pid);
    [DllImport("kernel32.dll")] public static extern bool SetConsoleCtrlHandler(System.IntPtr fn, bool ignore);
    [DllImport("kernel32.dll")] public static extern bool GenerateConsoleCtrlEvent(uint signal, uint group);
}
"@
[void][LoreConsole]::FreeConsole()
if (![LoreConsole]::AttachConsole(SERVER_ID)) { exit 11 }
if (![LoreConsole]::SetConsoleCtrlHandler([IntPtr]::Zero, $true)) { exit 12 }
if (![LoreConsole]::GenerateConsoleCtrlEvent(0, 0)) { exit 13 }
Start-Sleep -Milliseconds 200
'@
    $code = $code.Replace('SERVER_ID', [string]$instance.Id)
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    & powershell.exe -NoProfile -NonInteractive -EncodedCommand $encoded
    if ($LASTEXITCODE -ne 0) {
        $stage = switch ($LASTEXITCODE) {
            11 { 'AttachConsole' }
            12 { 'SetConsoleCtrlHandler' }
            13 { 'GenerateConsoleCtrlEvent' }
            default { 'PowerShell' }
        }
        throw "Console helper failed at $stage for PID $($instance.Id) (exit $LASTEXITCODE)"
    }
    if (!$instance.WaitForExit(30000)) {
        throw "Timed out waiting 30s for PID $($instance.Id) to exit after sending Ctrl+C"
    }
}
if (!(Get-LoreInstance)) {
    Remove-Item -LiteralPath $PidFile -ErrorAction SilentlyContinue
}
