$ErrorActionPreference = 'Stop'
$build = Join-Path $PSScriptRoot '..\..\build\windows'
$version = (Get-Content (Join-Path $PSScriptRoot '..\package.json') -Raw | ConvertFrom-Json).version
$installer = Join-Path $build "Dora-Windows-x64-$version-Setup.exe"
$binaryVersion = [Diagnostics.FileVersionInfo]::GetVersionInfo((Resolve-Path $installer).Path)
$expectedVersion = [Version]$version
if ($binaryVersion.FileMajorPart -ne $expectedVersion.Major -or $binaryVersion.FileMinorPart -ne $expectedVersion.Minor -or $binaryVersion.FileBuildPart -ne $expectedVersion.Build) { throw 'Installer version differs from the package manifest' }
$process = Start-Process -FilePath (Resolve-Path $installer) -ArgumentList '/S' -Wait -PassThru
if ($process.ExitCode -ne 0) { throw "Installer failed: $($process.ExitCode)" }
$exe = Join-Path $env:LOCALAPPDATA 'Programs\OctopCompanion\Dora.exe'
if (!(Test-Path $exe)) { throw 'Dora executable not installed' }
$installedVersion = (Get-Content (Join-Path (Split-Path $exe) 'companion-version.json') -Raw | ConvertFrom-Json).version
if ($installedVersion -ne $version) { throw 'Installed application version differs from the package manifest' }
$companionHome = Join-Path $env:LOCALAPPDATA 'OctopCompanion'
$startup = [Diagnostics.Stopwatch]::StartNew()
$app = Start-Process -FilePath $exe -PassThru
try {
  $health = $null
  # First launch unpacks the full runtime before the engine's own health wait begins.
  for ($i=0; $startup.Elapsed.TotalSeconds -lt 300; $i++) {
    Start-Sleep -Milliseconds 500
    if ($app.HasExited) { throw 'Installed Dora exited before readiness' }
    if ($i -eq 119) {
      $phase = Get-Content (Join-Path $companionHome 'Logs\dora.log') -Tail 1 -ErrorAction SilentlyContinue
      Write-Host "Startup at $($startup.Elapsed.TotalSeconds) seconds: $phase"
    }
    try {
      $port = [int](Get-Content (Join-Path $companionHome 'port') -Raw)
      $health = Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health/companion" -TimeoutSec 1
      if ($health.companion -and $health.instance) { break }
    } catch { }
  }
  if (!$health.companion) { throw 'Installed engine did not become ready within five minutes' }
  $startupSeconds = [Math]::Round($startup.Elapsed.TotalSeconds, 2)
  Copy-Item (Join-Path $companionHome 'Logs\dora.log') (Join-Path $build '..\windows-installed-dora.log')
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
  @{ installed = $true; independent_engine = $true; native_chat_window = $true; startup_seconds = $startupSeconds; uninstall_preserved_data = $true; real_employee_sso_tested = $false } | ConvertTo-Json | Set-Content (Join-Path $build '..\windows-installer-check.json')
} catch {
  $failure = $_
  $diagnostic = [ordered]@{
    error = $failure.ToString()
    elapsed_seconds = $startup.Elapsed.TotalSeconds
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
