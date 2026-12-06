<#
  Builds BatchTagHelper.exe and packages the NVDA add-on.
  Requires the .NET 8 SDK (https://dot.net) and internet access for NuGet on first build.

    .\build.ps1                  # small package (~4-6 MB); target PCs need the .NET 8 Desktop/Core runtime (x64)
    .\build.ps1 -SelfContained   # bigger package (~25-35 MB); runs without any .NET installed
#>
param([switch]$SelfContained)

$ErrorActionPreference = 'Stop'
$root   = $PSScriptRoot
$build  = Join-Path $root 'build'
$stage  = Join-Path $build 'addon'
$helper = Join-Path $build 'helper'
$bin    = Join-Path $stage 'globalPlugins\batchFileAndTagEditor\bin'

if (Test-Path $build) { Remove-Item $build -Recurse -Force }
New-Item -ItemType Directory -Path $stage | Out-Null

$sc = if ($SelfContained) { 'true' } else { 'false' }
dotnet publish (Join-Path $root 'BatchTagHelper\BatchTagHelper.csproj') `
    -c Release -r win-x64 --self-contained $sc `
    -p:PublishReadyToRun=true -o $helper
if ($LASTEXITCODE -ne 0) { throw 'dotnet publish failed' }

Copy-Item (Join-Path $root 'addon\*') $stage -Recurse -Force
New-Item -ItemType Directory -Path $bin -Force | Out-Null
Copy-Item (Join-Path $helper '*') $bin -Recurse -Force
Get-ChildItem $bin -Filter *.pdb -Recurse | Remove-Item -Force

foreach ($n in 'libFLAC.dll', 'FLAC.dll') {
    $p = Join-Path $root "native\$n"
    if (Test-Path $p) { Copy-Item $p $bin -Force }
}
if (-not (Test-Path (Join-Path $bin 'libFLAC.dll')) -and -not (Test-Path (Join-Path $bin 'FLAC.dll'))) {
    Write-Warning 'libFLAC.dll not found in .\native - FLAC output will report an error until you add it.'
}

# Zip with forward-slash entry names (what NVDA expects), manifest.ini at the archive root.
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$out = Join-Path $build 'batchFileAndTagEditor.nvda-addon'
$zip = [System.IO.Compression.ZipFile]::Open($out, 'Create')
try {
    Get-ChildItem $stage -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($stage.Length + 1).Replace('\', '/')
        [void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
            $zip, $_.FullName, $rel, [System.IO.Compression.CompressionLevel]::Optimal)
    }
} finally { $zip.Dispose() }

$mb = [math]::Round((Get-Item $out).Length / 1MB, 2)
Write-Host "Built $out ($mb MB)"
