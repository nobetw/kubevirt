#Requires -Version 5.1
<#
.SYNOPSIS
Check every file in a freshly extracted transfer against MANIFEST.sha256.
.DESCRIPTION
First check the ZIP with Get-FileHash against an independently trusted digest.
Run this local check before making changes or generating caches in the folder.
The manifest alone cannot establish who made the package. Exit 0 on success, 1 on failure.
#>
[CmdletBinding()]
param([ValidateNotNullOrEmpty()][string]$Root)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Test-TransferTree([IO.DirectoryInfo]$Directory, [string]$Prefix) {
    foreach ($item in $Directory.EnumerateFileSystemInfos()) {
        $name = $Prefix + $item.Name
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Links are not allowed.' }
        if (!$seen.Add($name)) { throw 'The extracted tree has a case collision.' }
        if ($item -is [IO.DirectoryInfo]) {
            if (!$folders.Contains($name)) { throw 'Unexpected folder in the extracted package.' }
            Test-TransferTree $item ($name + '/')
        } elseif (!$name.Equals('MANIFEST.sha256', [StringComparison]::Ordinal)) {
            if (!$files.ContainsKey($name)) { throw 'Unexpected file or filename case in the extracted package.' }
            $actual = (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash
            if ($actual -ne $files[$name]) { throw "SHA-256 mismatch for $name." }
            $null = $files.Remove($name)
        }
    }
}

try {
    # Windows PowerShell 5.1 can bind parameter defaults before PSScriptRoot is set.
    if (!$PSBoundParameters.ContainsKey('Root')) { $Root = Split-Path -Parent $PSScriptRoot }
    $path = [IO.Path]::Combine($PWD.ProviderPath, $Root)
    if ($path -match '^[\\/]{2}' -or $path -match '::') { throw 'Use a local filesystem path.' }
    $tree = [IO.DirectoryInfo]::new($path)
    if ([IO.Path]::DirectorySeparatorChar -eq '\' -and
        [IO.DriveInfo]::new($tree.Root.FullName).DriveType -eq [IO.DriveType]::Network) {
        throw 'Copy the package to a local drive first.'
    }
    if (!$tree.Exists -or ($tree.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Select the extracted folder itself. Missing folders and links are not allowed.'
    }
    $manifest = [IO.FileInfo]::new([IO.Path]::Combine($tree.FullName, 'MANIFEST.sha256'))
    if (!$manifest.Exists -or ($manifest.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $manifest.Length -gt 1MB) { throw 'Missing, linked or oversized manifest.' }

    $seen = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $files = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
    $folders = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    $text = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($manifest.FullName))
    foreach ($line in (($text -replace '\r?\n\z','') -split '\r?\n')) {
        if ($line -cnotmatch '\A([0-9a-f]{64})  ([A-Za-z0-9._/-]+)\z') { throw 'Malformed manifest.' }
        $hash, $name = $Matches[1], $Matches[2]
        if ($name -eq 'MANIFEST.sha256' -or !$seen.Add($name)) { throw 'Reserved or duplicate manifest entry.' }
        $parent = ''
        foreach ($part in $name.Split('/')) {
            if (!$part -or $part.EndsWith('.') -or $part -match '^(CON|NUL|PRN|AUX|COM[0-9]|LPT[0-9])(\.|$)') {
                throw 'Unsafe manifest path.'
            }
            if ($parent) { $null = $folders.Add($parent); $parent += '/' }
            $parent += $part
        }
        $files.Add($name, $hash)
    }
    foreach ($required in 'scripts/Test-Transfer.ps1','scripts/Deploy-Windows.ps1','scripts/deploy.py') {
        if (!$files.ContainsKey($required)) { throw "Manifest omits $required." }
    }
    $count = $files.Count
    $seen.Clear()
    Test-TransferTree $tree ''
    if ($files.Count) { throw "Missing $($files.Count) file(s) listed in the manifest." }
    Write-Output "Verified all $count files against MANIFEST.sha256."
    exit 0
} catch {
    [Console]::Error.WriteLine("Transfer verification failed. $($_.Exception.Message)")
    exit 1
}
