[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Archive,
    [Parameter(Mandatory)][string]$OutputDir,
    [string]$RepoRoot = (Split-Path -Parent $PSScriptRoot)
)
$ErrorActionPreference = 'Stop'
$launcherSource = Join-Path $RepoRoot 'launcher/CockpitReviewLauncher.cs'
$name = 'cockpit-review-panel-windows-x64.exe'
$output = Join-Path $OutputDir $name
$checksums = Join-Path $OutputDir 'SHA256SUMS.txt'
if (Test-Path -LiteralPath $checksums) { throw "Checksum file already exists: $checksums" }
$hash = (Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash.ToLowerInvariant()
$compiler = Join-Path $repoRoot 'scripts/build-embedded-zip-exe.ps1'
& $compiler -Source $launcherSource -Archive $Archive -ExpectedSha256 $hash -Output $output
$exeHash = (Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash.ToLowerInvariant()
[IO.File]::WriteAllText($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($checksums),
    "$exeHash  $name" + [char]10, [Text.Encoding]::ASCII)
