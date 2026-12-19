[CmdletBinding()]
param(
    [string]$Manifest = 'native/Cargo.lock',
    [string]$Output = 'native/THIRD_PARTY_LICENSES.txt',
    [string]$CargoHome = $env:CARGO_HOME
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Split-Path -Parent $Manifest)).ProviderPath
$lock = (Resolve-Path -LiteralPath $Manifest).ProviderPath
if ((Split-Path -Leaf $lock) -ne 'Cargo.lock') { throw 'Expected a Cargo.lock file.' }
if ($CargoHome) { $env:CARGO_HOME = $CargoHome }
$metadata = & cargo metadata --locked --format-version 1 --manifest-path (Join-Path $root 'Cargo.toml') | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or -not $metadata.packages) { throw 'Cannot read locked Cargo metadata.' }
$packages = @{}
foreach ($package in $metadata.packages) {
    $id = $package.id.ToString()
    if ($id -like 'path+*') { continue }
    $packages[$package.name + '@' + $package.version] = $package
}
$lines = [System.Collections.Generic.List[string]]::new()
[void]$lines.Add('Cockpit tag review native adapter - third-party license notices')
[void]$lines.Add('Generated from native/Cargo.lock using cargo metadata --locked.')
[void]$lines.Add('')
foreach ($key in ($packages.Keys | Sort-Object)) {
    $package = $packages[$key]
    # Cargo identifies the exact source even with a custom registry or an unset CARGO_HOME.
    $packageRoot = Get-Item -LiteralPath (Split-Path -Parent $package.manifest_path) -ErrorAction Stop
    if (-not $packageRoot) { throw "Cargo source not found for $key" }
    [void]$lines.Add(('----- ' + $key + ' | ' + ($package.license -join ', ') + ' -----'))
    $notice = Get-ChildItem -LiteralPath $packageRoot.FullName -File -Recurse |
        Where-Object { $_.Name -match '^(LICENSE|COPYING|NOTICE)([._-].*)?$' } |
        Sort-Object FullName
    if (-not $notice) {
        [void]$lines.Add("SPDX: $($package.license). This package does not ship a standalone license file in the cached source. Refer to its SPDX expression and Cargo registry source package named $key.")
    } else {
        foreach ($file in $notice) {
            [void]$lines.Add(("FILE: " + [IO.Path]::GetRelativePath($packageRoot.FullName, $file.FullName)))
            [void]$lines.Add([IO.File]::ReadAllText($file.FullName))
        }
    }
    [void]$lines.Add('')
}
$target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)
[IO.Directory]::CreateDirectory((Split-Path -Parent $target))
[IO.File]::WriteAllText($target, ($lines -join [Environment]::NewLine) + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
Write-Output "Wrote $target"
