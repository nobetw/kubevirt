#Requires -Version 5.1
# Offline tests. Create all fixtures in a temporary folder and run the verifier in a child process.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$temp = Join-Path ([IO.Path]::GetTempPath()) ('transfer tests ' + [guid]::NewGuid().ToString('N'))
$package = Join-Path $temp 'rke2-windows'
$verifier = Join-Path $package 'scripts/Test-Transfer.ps1'
$manifest = Join-Path $package 'MANIFEST.sha256'
$engine = if ($PSVersionTable.PSEdition -eq 'Desktop') { Join-Path $PSHOME 'powershell.exe' }
          elseif ([IO.Path]::DirectorySeparatorChar -eq '\') { Join-Path $PSHOME 'pwsh.exe' }
          else { Join-Path $PSHOME 'pwsh' }

function Assert-Transfer([string]$Case, [int]$Expected = 1, [switch]$DefaultRoot) {
    $options = if (!$DefaultRoot) { @('-Root', $package) }
    $ErrorActionPreference = 'Continue'
    $output = (& $engine -NoProfile -NonInteractive -File $verifier @options 2>&1) -join ' '
    if ($LASTEXITCODE -ne $Expected -or ($Expected -eq 0 -and $output -notmatch 'Verified all 4 files') -or
        ($Expected -eq 1 -and $output -notmatch 'Transfer verification failed')) {
        throw "$Case expected exit $Expected, got $LASTEXITCODE. $output"
    }
}

try {
    $null = [IO.Directory]::CreateDirectory((Join-Path $package 'scripts'))
    $null = [IO.Directory]::CreateDirectory((Join-Path $package '.github/workflows'))
    Copy-Item -LiteralPath (Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts/Test-Transfer.ps1') -Destination $verifier
    $names = 'scripts/Test-Transfer.ps1','scripts/Deploy-Windows.ps1','scripts/deploy.py','.github/workflows/demo.yml'
    $lines = foreach ($name in $names) {
        $file = Join-Path $package $name
        if (![IO.File]::Exists($file)) { [IO.File]::WriteAllText($file, 'fixture') }
        (Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash.ToLowerInvariant() + '  ' + $name
    }
    $valid = ($lines -join [char]10) + [char]10
    Assert-Transfer 'missing manifest'
    [IO.File]::WriteAllText($manifest, $valid)
    Assert-Transfer 'default root' 0 -DefaultRoot
    Assert-Transfer 'explicit root' 0

    $bad = @{
        Empty = ''
        MissingRequired = ($lines[0,1,3] -join [char]10)
        Duplicate = $valid + $lines[1]
        Collision = $valid + $lines[2].Replace('deploy.py','DEPLOY.py')
        UppercaseHash = $valid.ToUpperInvariant()
        IncorrectSpacing = $valid.Replace('  ', ' ')
        Parent = $valid.Replace('demo.yml','../demo.yml')
        EmptyComponent = $valid.Replace('demo.yml','/demo.yml')
        Absolute = $valid.Replace('.github','/.github')
        Device = $valid.Replace('demo.yml','CON.yml')
        AlternateStream = $valid.Replace('demo.yml','demo.yml:extra')
        Reserved = $valid.Replace('.github/workflows/demo.yml','MANIFEST.sha256')
    }
    foreach ($case in $bad.Keys) {
        [IO.File]::WriteAllText($manifest, $bad[$case])
        Assert-Transfer $case
    }
    [IO.File]::WriteAllText($manifest, $valid)
    $extra = Join-Path $package '.extra'
    [IO.File]::WriteAllText($extra, 'extra')
    if ([IO.Path]::DirectorySeparatorChar -eq '\') { [IO.File]::SetAttributes($extra, [IO.FileAttributes]::Hidden) }
    Assert-Transfer 'extra hidden file'
    [IO.File]::Delete($extra)
    [IO.File]::WriteAllText($file, 'altered')
    Assert-Transfer 'changed file'
    [IO.File]::Delete($file)
    Assert-Transfer 'missing file'
    $outside = Join-Path $temp 'outside'
    [IO.File]::WriteAllText($outside, 'fixture')
    try { $link = New-Item -ItemType SymbolicLink -Path $file -Target $outside }
    catch { $link = $null; Write-Warning 'Symbolic links unavailable. Skipping link tests.' }
    if ($link) {
        Assert-Transfer 'linked file with matching bytes'
        [IO.File]::Delete($file)
        $workflows = Join-Path $package '.github/workflows'
        $external = Join-Path $temp 'elsewhere'
        [IO.Directory]::Move($workflows, $external)
        [IO.File]::Move($outside, (Join-Path $external 'demo.yml'))
        $null = New-Item -ItemType SymbolicLink -Path $workflows -Target $external
        Assert-Transfer 'linked directory with matching contents'
    }
    Write-Output 'Transfer checks passed.'
} finally {
    if ([IO.Directory]::Exists($temp)) { [IO.Directory]::Delete($temp, $true) }
}
