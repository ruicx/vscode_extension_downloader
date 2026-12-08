param(
    [Parameter(Position = 0)]
    [string]$BundlePath = (Join-Path $PSScriptRoot 'vsix_downloads')
)

$ErrorActionPreference = 'Stop'
$bundle = (Get-Item -LiteralPath $BundlePath).FullName
$build = Get-Content -LiteralPath (Join-Path $bundle 'client/build.json') -Raw | ConvertFrom-Json
if ($build.version -cnotmatch '^[0-9a-f]{40}$') {
    throw 'Invalid VS Code commit in client/build.json.'
}

$code = (Get-Command code -CommandType Application | Select-Object -First 1).Source
$version = @(& $code --version)
if ($LASTEXITCODE -ne 0 -or $version.Count -lt 3 -or
    $version[1].Trim() -cne $build.version -or $version[2].Trim() -ne 'x64') {
    throw ("Install the matching Windows x64 VS Code from client/ (commit {0})." -f $build.version)
}

$manifest = 'tasks.csv'
$delimiter = [char]','
if (!(Test-Path -LiteralPath (Join-Path $bundle $manifest))) {
    $manifest = 'tasks.log'
    $delimiter = [char]9
}
$packages = @(
    Import-Csv -LiteralPath (Join-Path $bundle $manifest) -Delimiter $delimiter -Encoding UTF8 |
        Where-Object platform -eq 'win32-x64'
)
$failed = @($packages | Where-Object status -eq 'failed')
if ($failed.Count) {
    throw ("The Windows bundle has failed downloads for {0}. See {1}." -f ($failed.id -join ', '), $manifest)
}
$packages = @($packages | Where-Object status -in 'cached', 'downloaded')
if (!$packages.Count) {
    throw "No Windows x64 packages found in ${manifest}."
}

$seen = @{}
foreach ($package in $packages) {
    $name = "$($package.id)@$($package.version)"
    $expected = "windows/$($package.id)-$($package.version)-win32-x64.vsix"
    if ($package.id -notmatch '^[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9-]*$' -or
        $package.version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z0-9.-]+)?(?:\+[a-z0-9.-]+)?$' -or
        $package.file -ne $expected -or $seen.ContainsKey($package.id)) {
        throw "Invalid or duplicate package entry for $name in ${manifest}."
    }
    if (!(Test-Path -LiteralPath (Join-Path $bundle $expected) -PathType Leaf)) {
        throw ("Missing package {0}." -f $expected)
    }
    $seen[$package.id] = $name
}

$installed = @(& $code --list-extensions --show-versions)
if ($LASTEXITCODE -ne 0) { throw 'Could not list installed Windows extensions.' }
$pending = @($packages | Where-Object { "$($_.id)@$($_.version)" -notin $installed })

$installFailed = $false
Push-Location -LiteralPath $bundle
try {
    # Keep the command line below the code.cmd length limit.
    for ($start = 0; $start -lt $pending.Count; $start += 12) {
        $options = @('--do-not-include-pack-dependencies')
        for ($index = $start; $index -lt [Math]::Min($start + 12, $pending.Count); $index++) {
            $options += '--install-extension', $pending[$index].file
        }
        & $code @options
        if ($LASTEXITCODE -ne 0) { $installFailed = $true }
    }
}
finally {
    Pop-Location
}

$installed = @(& $code --list-extensions --show-versions)
if ($LASTEXITCODE -ne 0) { throw 'Could not verify installed Windows extensions.' }
$missing = @($seen.Values | Where-Object { $_ -notin $installed } | Sort-Object)
if ($installFailed -or $missing.Count) {
    throw ("Installation did not fully match the bundle. Check the CLI output and these versions: {0}" -f ($missing -join ', '))
}
Write-Output ("Verified {0} local Windows extensions." -f $packages.Count)
