# Run once in PowerShell from the extracted LectureNote folder (current user only).
$base = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe = Join-Path $base '.venv\Scripts\pythonw.exe'
if (!(Test-Path $exe)) { throw 'Run setup.bat first.' }
$script = Join-Path $base 'app\start_background.py'
$action = New-ScheduledTaskAction -Execute $exe -Argument ('"'+$script+'"') -WorkingDirectory $base
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
Register-ScheduledTask -TaskName 'LectureNote' -Action $action -Trigger $trigger -Description 'Local lecture transcription and notes' -Force | Out-Null
Write-Host 'Registered LectureNote auto-start on logon. Run start.bat for foreground testing.'
