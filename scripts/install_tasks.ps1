param(
    [switch]$Uninstall,
    [switch]$StartNow
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$UserId = "$env:USERDOMAIN\$env:USERNAME"

$Tasks = @(
    @{
        Name        = "MakerChecker-Dashboard"
        Arguments   = "-m dashboard --host 127.0.0.1 --port 8895 --replace"
        Description = "Runs the Maker-Checker local web dashboard on 127.0.0.1:8895 windowlessly at user logon."
    },
    @{
        Name        = "MakerChecker-Runner"
        Arguments   = "-m runner run --replace"
        Description = "Runs the Maker-Checker GitHub polling runner loop windowlessly at user logon."
    }
)

if ($Uninstall) {
    foreach ($t in $Tasks) {
        $existing = Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
        if ($existing) {
            Stop-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false
            Write-Host "Removed scheduled task: $($t.Name)"
        } else {
            Write-Host "Task not found (skipped): $($t.Name)"
        }
    }
    exit 0
}

$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $PythonW) {
    $Py = (Get-Command python.exe -ErrorAction Stop).Source
    $PythonW = Join-Path (Split-Path -Parent $Py) "pythonw.exe"
}
if (-not (Test-Path $PythonW)) {
    throw "pythonw.exe not found next to python.exe"
}

foreach ($t in $Tasks) {
    $existing = Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
    if ($existing) {
        Stop-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
    }

    $action = New-ScheduledTaskAction `
        -Execute $PythonW `
        -Argument $t.Arguments `
        -WorkingDirectory $RepoRoot

    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId

    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances Parallel

    $principal = New-ScheduledTaskPrincipal `
        -UserId $UserId `
        -LogonType Interactive `
        -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $t.Name `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $principal `
        -Description $t.Description `
        -Force | Out-Null

    Write-Host "Registered windowless task: $($t.Name) -> $PythonW $($t.Arguments)"

    if ($StartNow) {
        Start-ScheduledTask -TaskName $t.Name
        Write-Host "Started scheduled task: $($t.Name)"
    }
}

Get-ScheduledTask -TaskName "MakerChecker-*" |
    Select-Object TaskName, State, @{N="User";E={$_.Principal.UserId}}, @{N="Executable";E={$_.Actions[0].Execute}} |
    Format-Table -AutoSize
