$ErrorActionPreference = 'Stop'
$build = Join-Path $PSScriptRoot '..\..\build\windows'
$installer = Join-Path $build 'Dora-Windows-x64-0.10.17-Setup.exe'
$process = Start-Process -FilePath (Resolve-Path $installer) -ArgumentList '/S' -Wait -PassThru
if ($process.ExitCode -ne 0) { throw "Installer failed: $($process.ExitCode)" }
$exe = Join-Path $env:LOCALAPPDATA 'Programs\OctopCompanion\Dora.exe'
if (!(Test-Path $exe)) { throw 'Dora executable not installed' }
$companionHome = Join-Path $env:LOCALAPPDATA 'OctopCompanion'
$app = Start-Process -FilePath $exe -PassThru -RedirectStandardOutput (Join-Path $build '..\windows-installed-stdout.log') -RedirectStandardError (Join-Path $build '..\windows-installed-stderr.log')
try {
  $health = $null
  for ($i=0; $i -lt 240; $i++) {
    Start-Sleep -Milliseconds 500
    if ($app.HasExited) { throw 'Installed Dora exited before readiness' }
    try {
      $port = [int](Get-Content (Join-Path $companionHome 'port') -Raw)
      $health = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health/companion" -TimeoutSec 1
      if ($health.companion -and $health.instance) { break }
    } catch { }
  }
  if (!$health.companion) { throw 'Installed engine did not become ready' }
  $app.Refresh()
  if (!$app.MainWindowHandle) { throw 'Installed app has no visible chat window' }
  $sentinel = Join-Path $companionHome 'Data\uninstall-preserves-data.txt'
  Set-Content $sentinel 'isolated Windows installer preservation test'
  # Only the acceptance process created above is ended. Its own engine observes stdin EOF.
  Stop-Process -Id $app.Id -Force
  Start-Sleep -Seconds 2
  $uninstall = Join-Path (Split-Path $exe) 'Uninstall.exe'
  $uninstaller = Start-Process -FilePath $uninstall -ArgumentList '/S' -Wait -PassThru
  if ($uninstaller.ExitCode -ne 0) { throw 'Silent uninstall failed' }
  for ($i=0; $i -lt 80 -and (Test-Path $exe); $i++) { Start-Sleep -Milliseconds 250 }
  if (Test-Path $exe) { throw 'Uninstaller did not remove application files' }
  if (!(Test-Path $sentinel)) { throw 'Uninstall removed member data' }
  @{ installed = $true; independent_engine = $true; native_chat_window = $true; uninstall_preserved_data = $true; real_employee_sso_tested = $false } | ConvertTo-Json | Set-Content (Join-Path $build '..\windows-installer-check.json')
} catch {
  $failure = $_
  $diagnostic = [ordered]@{
    error = $failure.ToString()
    app_exited = $app.HasExited
    expected_home = $companionHome
    port_file = Test-Path (Join-Path $companionHome 'port')
    health = $health
    caches = @()
  }
  $engineHome = Join-Path $companionHome 'Engine'
  if (Test-Path $engineHome) {
    $diagnostic.caches = @(Get-ChildItem $engineHome -Directory | ForEach-Object {
      @{
        name = $_.Name
        ready = Test-Path (Join-Path $_.FullName '.ready')
        files = @(Get-ChildItem $_.FullName -Recurse -File -ErrorAction SilentlyContinue).Count
      }
    })
  }
  $diagnostic | ConvertTo-Json -Depth 6 | Tee-Object -FilePath (Join-Path $build '..\windows-installer-diagnostic.json') | Write-Host
  $runtimeLog = Join-Path $companionHome 'Logs\dora.log'
  if (Test-Path $runtimeLog) {
    Copy-Item $runtimeLog (Join-Path $build '..\windows-installed-dora.log')
  }
  Get-ChildItem (Join-Path $build '..\windows-installed-*.log') | ForEach-Object {
    Write-Host "--- $($_.Name) ---"
    Get-Content $_.FullName -Tail 100
  }
  throw $failure
} finally {
  if (!$app.HasExited) { Stop-Process -Id $app.Id -Force }
}
