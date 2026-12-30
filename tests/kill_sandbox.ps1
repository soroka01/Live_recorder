# Ends the processes started from a test sandbox (their command line contains the sandbox folder name).
# The pattern is a plain text, compared as it is: a path with [ or ] in it is not a wildcard.
param([Parameter(Mandatory = $true)][string]$Pattern)
function Find-Sandbox { Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($Pattern, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and $_.ProcessId -ne $PID } }
foreach ($p in Find-Sandbox) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1
"left: " + (Find-Sandbox | Measure-Object).Count
