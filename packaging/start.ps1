param([switch]$Foreground)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'stop.ps1')
$lock = Join-Path $PSScriptRoot '.starting'
$handle = [IO.File]::Open($lock, 'OpenOrCreate', 'ReadWrite', 'None')
try {
    if (Get-LoreInstance) { throw 'Instance is already running' }
    Remove-Item -LiteralPath $PidFile -ErrorAction SilentlyContinue
    $logs = Join-Path $PSScriptRoot 'logs'
    [void][IO.Directory]::CreateDirectory($logs)
    [IO.File]::AppendAllText((Join-Path $logs 'app.log'), '')
    $null = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'local.toml') -Raw
    if ($Foreground) {
        # A foreground stop can race a readiness probe. Wait on the server itself.
        $instance = Start-Process -FilePath $Binary -ArgumentList '--config .' -PassThru `
            -WindowStyle Normal -WorkingDirectory $PSScriptRoot
        $null = $instance.Handle  # Keep the exit code available after the process exits.
        Set-Content -LiteralPath $PidFile -Value $instance.Id -Encoding Ascii
    } else {
        $command = '/d /c bin\loreserver.exe --config . >> logs\server.log 2>&1'
        $shell = Start-Process -FilePath $env:ComSpec -ArgumentList $command -PassThru `
            -WindowStyle Hidden -WorkingDirectory $PSScriptRoot
        $ready = $false
        $limit = [DateTime]::UtcNow.AddSeconds(20)
        while (!$shell.HasExited -and [DateTime]::UtcNow -lt $limit) {
            Start-Sleep -Milliseconds 150
            if (!$instance) {
                $child = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($shell.Id) AND Name='loreserver.exe'" |
                    Where-Object { $_.ExecutablePath -eq $Binary } | Select-Object -First 1
                if (!$child) { continue }
                Set-Content -LiteralPath $PidFile -Value $child.ProcessId -Encoding Ascii
                $instance = Get-LoreInstance
            }
            if (!$instance) { continue }
            Push-Location -LiteralPath $PSScriptRoot
            try {
                $listener = & $Binary --check-listener | Select-Object -Last 1
                $probeExit = $LASTEXITCODE
            } finally {
                Pop-Location
            }
            if ($probeExit -eq 3) { continue }
            if ($probeExit -ne 0 -or $listener -notmatch '^grpc-listener=.+:(\d+)$') { break }
            $port = [int]$Matches[1]
            if (Get-NetTCPConnection -State Listen -LocalPort $port -OwningProcess $instance.Id -ErrorAction SilentlyContinue) {
                $ready = $true
                break
            }
        }
        if (!$ready) {
            & (Join-Path $PSScriptRoot 'stop.ps1')
            throw 'Startup failed. Check logs\server.log'
        }
    }
} finally {
    $handle.Dispose()
}
if ($Foreground) {
    $instance.WaitForExit()
    $recorded = Get-Content -LiteralPath $PidFile -ErrorAction SilentlyContinue
    if ($recorded -eq [string]$instance.Id) {
        Remove-Item -LiteralPath $PidFile -ErrorAction SilentlyContinue
    }
    exit $instance.ExitCode
}
