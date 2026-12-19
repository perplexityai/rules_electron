param(
  [Parameter(Mandatory=$true)][string]$Output,
  [Parameter(Mandatory=$true)][string]$Ready
)
$ErrorActionPreference = 'Stop'
$names = @('sample-desktop.exe', 'Sample-2.0.0.exe', 'installer.exe', 'Uninstall.exe')
$script:nsisTraceCount = 0
$script:resolvedStarts = 0
$script:truncatedStarts = 0
$script:installerHandles = @{}
$script:seenInstallerPids = @{}
$script:installerHandleMisses = 0
$script:owned = @{}
$script:pending = @{}
function Resolve-NsisName([uint32]$Identifier, [string]$EventName) {
  if ($names -contains $EventName) { return ($names | Where-Object { $_ -ieq $EventName } | Select-Object -First 1) }
  if ($EventName.Length -ge 14 -and $EventName.Length -le 15) {
    $matchingNames = @($names | Where-Object { $_.Length -gt $EventName.Length -and $_.Substring(0, $EventName.Length) -ieq $EventName })
    if ($matchingNames.Count -eq 1) {
      $script:truncatedStarts += 1
      [System.IO.File]::WriteAllText(($Output + '.truncated'), [string]$script:truncatedStarts)
      return $matchingNames[0]
    }
  }
  if ($EventName -inotmatch '^(sample|instal|uninstal)') { return $null }
  $process = $null
  try {
    $process = [System.Diagnostics.Process]::GetProcessById($Identifier)
    $name = $process.ProcessName + '.exe'
    if ($names -notcontains $name) {
      $name = [System.IO.Path]::GetFileName($process.MainModule.FileName)
    }
    if ($names -contains $name) {
      $script:resolvedStarts += 1
      [System.IO.File]::WriteAllText(($Output + '.resolved'), [string]$script:resolvedStarts)
      return ($names | Where-Object { $_ -ieq $name } | Select-Object -First 1)
    }
  } catch {
  } finally {
    if ($process) { $process.Dispose() }
  }
  return $null
}
function Track-Installer([uint32]$Identifier, [uint64]$TraceTime) {
  if ($script:installerHandles.ContainsKey($Identifier)) { return }
  $process = $null
  try {
    $process = [System.Diagnostics.Process]::GetProcessById($Identifier)
    $null = $process.Handle
    $started = [uint64]$process.StartTime.ToUniversalTime().ToFileTimeUtc()
    if ($process.ProcessName -ine 'Sample-2.0.0' -or $started -gt $TraceTime -or
        $TraceTime - $started -gt 50000000) { throw 'Installer PID lifetime mismatch' }
    $script:installerHandles[$Identifier] = $process
    $process = $null
  } catch {
    $script:installerHandleMisses += 1
  } finally {
    if ($process) { $process.Dispose() }
  }
}
function Write-NsisEvent([string]$Name, [string]$Stage, $ExitCode) {
  if ($script:nsisTraceCount -ge 128) { return }
  $record = @{name=$Name; stage=$Stage; exit_code=$ExitCode}
  [System.IO.File]::AppendAllText($Output, ($record | ConvertTo-Json -Compress) + [Environment]::NewLine)
  $script:nsisTraceCount += 1
}
function Scan-InstallerProcesses {
  $candidates = @()
  try {
    $candidates = @([System.Diagnostics.Process]::GetProcessesByName('Sample-2.0.0'))
  } catch {
    return
  }
  foreach ($process in $candidates) {
    $keep = $false
    try {
      $identifier = [uint32]$process.Id
      if ($script:seenInstallerPids.ContainsKey($identifier)) { continue }
      $null = $process.Handle
      if ($process.ProcessName -ine 'Sample-2.0.0') { continue }
      $started = [uint64]$process.StartTime.ToUniversalTime().ToFileTimeUtc()
      $script:seenInstallerPids[$identifier] = $true
      $script:installerHandles[$identifier] = $process
      $keep = $true
      $script:owned[$identifier] = @{Name='Sample-2.0.0.exe'; Started=$started}
      Write-NsisEvent 'Sample-2.0.0.exe' 'start' $null
      if ($script:pending.ContainsKey($identifier)) {
        if ($script:pending[$identifier].Stopped -ge $started) {
          Write-NsisEvent 'Sample-2.0.0.exe' 'stop' $script:pending[$identifier].Code
          $script:owned.Remove($identifier)
        }
        $script:pending.Remove($identifier)
      }
    } catch {
      $script:installerHandleMisses += 1
    } finally {
      if (-not $keep) { $process.Dispose() }
    }
  }
}
function Write-InstallerState {
  $running = 0
  $unknown = 0
  $codes = @()
  foreach ($entry in @($script:installerHandles.GetEnumerator())) {
    $identifier = [uint32]$entry.Key
    $process = $entry.Value
    try {
      if ($process.HasExited) {
        $code = [uint32]([int64]$process.ExitCode -band [int64]4294967295)
        $codes += $code
        if ($script:owned.ContainsKey($identifier)) {
          Write-NsisEvent $script:owned[$identifier].Name 'stop' $code
          $script:owned.Remove($identifier)
        }
      } else {
        $running += 1
      }
    } catch { $unknown += 1 }
  }
  $state = @{tracked=$script:installerHandles.Count; running=$running; unknown=$unknown;
             handle_misses=$script:installerHandleMisses; exit_codes=@($codes);
             queued_events=@(Get-Event -ErrorAction SilentlyContinue).Count}
  [System.IO.File]::WriteAllText(($Output + '.state'), ($state | ConvertTo-Json -Compress))
}
try {
  Register-WmiEvent -Query 'SELECT * FROM Win32_ProcessStartTrace' -SourceIdentifier 'nsis-start' | Out-Null
  Register-WmiEvent -Query 'SELECT * FROM Win32_ProcessStopTrace' -SourceIdentifier 'nsis-stop' | Out-Null
  [System.IO.File]::WriteAllText($Ready, 'ready')
  $timer = [System.Diagnostics.Stopwatch]::StartNew()
  $lastScanMs = [int64]-1000
  while ($timer.Elapsed.TotalSeconds -lt 240 -and $script:nsisTraceCount -lt 128) {
    $forceScan = $false
    foreach ($notice in @(Wait-Event -Timeout 1)) {
      $trace = $notice.SourceEventArgs.NewEvent
      $traceProcessId = [uint32]$trace.ProcessID
      $traceTime = [uint64]$trace.TIME_CREATED
      if ($notice.SourceIdentifier -eq 'nsis-start') {
        $name = Resolve-NsisName $traceProcessId ([string]$trace.ProcessName)
        if (-not $name) {
          Remove-Event -EventIdentifier $notice.EventIdentifier
          continue
        }
        if ($name -ieq 'Sample-2.0.0.exe') {
          if ($script:seenInstallerPids.ContainsKey($traceProcessId)) {
            Remove-Event -EventIdentifier $notice.EventIdentifier
            continue
          }
          $script:seenInstallerPids[$traceProcessId] = $true
          Track-Installer $traceProcessId $traceTime
        } elseif ($name -ieq 'Uninstall.exe') {
          $forceScan = $true
        }
        $script:owned[$traceProcessId] = @{Name=$name; Started=$traceTime}
        Write-NsisEvent $script:owned[$traceProcessId].Name 'start' $null
        if ($script:pending.ContainsKey($traceProcessId)) {
          if ($script:pending[$traceProcessId].Stopped -ge $traceTime) {
            Write-NsisEvent $script:owned[$traceProcessId].Name 'stop' $script:pending[$traceProcessId].Code
            $script:owned.Remove($traceProcessId)
          }
          $script:pending.Remove($traceProcessId)
        }
      } elseif ($notice.SourceIdentifier -eq 'nsis-stop') {
        if ($script:owned.ContainsKey($traceProcessId)) {
          if ($traceTime -ge $script:owned[$traceProcessId].Started) {
            Write-NsisEvent $script:owned[$traceProcessId].Name 'stop' ([uint32]$trace.ExitStatus)
            $script:owned.Remove($traceProcessId)
          }
        } elseif ($script:pending.Count -lt 4096) {
          # Keep numeric events briefly when stop delivery precedes start delivery.
          $script:pending[$traceProcessId] = @{Stopped=$traceTime; Code=[uint32]$trace.ExitStatus}
        }
      }
      Remove-Event -EventIdentifier $notice.EventIdentifier
    }
    if ($forceScan -or ($timer.ElapsedMilliseconds - $lastScanMs) -ge 200) {
      Scan-InstallerProcesses
      $lastScanMs = $timer.ElapsedMilliseconds
    }
    Write-InstallerState
  }
} finally {
  foreach ($process in $script:installerHandles.Values) { $process.Dispose() }
  Unregister-Event -SourceIdentifier 'nsis-start' -ErrorAction SilentlyContinue
  Unregister-Event -SourceIdentifier 'nsis-stop' -ErrorAction SilentlyContinue
}
