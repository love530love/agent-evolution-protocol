param(
  # Separate, deliberately tiny task: it never owns the host, it only asks the
  # Task Scheduler to start AEP-DesktopHost again.  Ownership stays with the
  # logon task, so "which task runs the host" keeps exactly one answer.
  [string]$TaskName = "AEP-DesktopHost-Keepalive",
  [string]$HostTaskName = "AEP-DesktopHost",
  [int]$IntervalMinutes = 5
)
$ErrorActionPreference = 'Stop'
if ($IntervalMinutes -lt 1) { throw "IntervalMinutes must be at least 1" }
# The host task was created by an elevated registration on this machine, so
# rewriting IT is denied to a normal user; creating a new task is not.  That is
# why self-healing lives in a second task instead of a second trigger.
$userId = "$env:USERDOMAIN\$env:USERNAME"
$startBoundary = (Get-Date).AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:ss')
function Escape-AepXml([string]$value) {
  $value.Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;').Replace('"', '&quot;')
}
$taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>AEP keep-alive: starts $HostTaskName again if it is not running. Never owns the host itself.</Description></RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <StartBoundary>$startBoundary</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition><Interval>PT$($IntervalMinutes)M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$(Escape-AepXml $userId)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT1M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>C:\Windows\System32\cmd.exe</Command>
      <Arguments>/c schtasks /Run /TN $HostTaskName &gt;nul 2&gt;&amp;1 &amp; exit /b 0</Arguments>
    </Exec>
  </Actions>
</Task>
"@
$xmlPath = Join-Path $env:TEMP ("aep-keepalive-{0}.xml" -f [guid]::NewGuid().ToString('N'))
try {
  [IO.File]::WriteAllText($xmlPath, $taskXml, [Text.UnicodeEncoding]::new($false, $true))
  & schtasks.exe /Create /TN $TaskName /XML $xmlPath /F
  if ($LASTEXITCODE -ne 0) { throw "schtasks registration failed with exit code $LASTEXITCODE" }
} finally {
  Remove-Item -LiteralPath $xmlPath -Force -ErrorAction SilentlyContinue
}
Write-Output "Registered ${TaskName}: every $IntervalMinutes minute(s) it starts $HostTaskName if it is not already running."
Write-Output "A running host is never duplicated: $HostTaskName uses MultipleInstances IgnoreNew."
Write-Output "Remove with: schtasks /Delete /TN $TaskName /F"
