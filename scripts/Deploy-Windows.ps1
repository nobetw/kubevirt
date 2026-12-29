#Requires -Version 5.1
<#
.SYNOPSIS
Stage Windows media from JFrog Artifactory and provision a KubeVirt VM.
.DESCRIPTION
Keep the scripts folder together. Plan prepares the
media and prints a VM definition without cluster access. Fetch only stages files.
Deploy checks the Windows host, media and target cluster before any cluster
changes. Use -ReportPath with a new JSON filename to save validation results.
.EXAMPLE
.\scripts\Deploy-Windows.ps1 -Operation Plan -ConfigPath C:\KubeVirt\jump.json
.EXAMPLE
.\scripts\Deploy-Windows.ps1 -Operation Deploy -CreateNamespace
.EXAMPLE
.\scripts\Deploy-Windows.ps1 -Operation Plan -Source import -ImportProfile ws01-ova -ConfigPath C:\KubeVirt\jump.json
.EXAMPLE
.\scripts\Deploy-Windows.ps1 -Operation Finalize -VMName ws01 -Namespace winlab
#>
[CmdletBinding()]
param(
    [ValidateSet('Plan','Fetch','Deploy','Finalize')][string]$Operation = 'Deploy',
    [ValidateSet('iso','import')][string]$Source,
    [string]$ImportProfile,
    [string]$ConfigPath,
    [string]$ArtifactoryUrl,
    [ValidateSet('Bearer','Basic','Anonymous')][string]$AuthMode,
    [string]$Username,
    [securestring]$AccessToken,
    [string]$WindowsArtifact, [string]$VirtioArtifact,
    [string]$WindowsSha256, [string]$VirtioSha256,
    [string]$CacheDirectory,
    [string]$WindowsIso, [string]$VirtioIso,
    [string]$PythonExe,
    [string]$Kubeconfig,
    [Alias('Name')][string]$VMName,
    [string]$Namespace, [string]$StorageClass, [string]$KubeContext,
    [string]$Cpu, [string]$Memory, [string]$DiskSize,
    [string]$CdiNamespace, [string]$UploadProxyUrl, [string]$Timeout,
    [switch]$CreateNamespace, [switch]$NonInteractive,
    [string]$ReportPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'JumpServer.Common.ps1')
$settings = @{}
$profiles = @{}
$script:http = $null
$script:baseUrl = $null
$script:tokenText = $null
$script:runtimeDir = $null
$originalToken = $env:JFROG_ACCESS_TOKEN
$originalPath = $env:PATH
$originalKubeconfig = $env:KUBECONFIG
$originalTls = [Net.ServicePointManager]::SecurityProtocol
$hostChecks = $null
$results = [Collections.Generic.List[object]]::new()
$failureStep = 'Source and jump configuration'

function Resolve-DeploymentSource {
    $choice = if ($Source) { $Source } else { $env:DEPLOYMENT_SOURCE }
    if (!$choice -and !$NonInteractive -and $Operation -ne 'Finalize') {
        $choice = (Read-Host 'Choose source (1 = fresh ISO installation, 2 = import OVF/OVA from JFrog) [1]').Trim()
        if ($choice -eq '1') { $choice = 'iso' }
        if ($choice -eq '2') { $choice = 'import' }
    }
    if (!$choice) { $choice = 'iso' }
    if ($choice -notin @('iso','import')) { throw 'Choose iso or import for the deployment source.' }
    if ($choice -eq 'import') {
        if ($Operation -eq 'Finalize') { throw 'Finalize applies only to fresh ISO installations.' }
        if ($WindowsIso -or $VirtioIso -or $WindowsArtifact -or $VirtioArtifact -or $WindowsSha256 -or $VirtioSha256) {
            throw 'Remove ISO arguments when importing an existing VM.'
        }
    } elseif ($ImportProfile -or $env:IMPORT_PROFILE) {
        throw 'An import profile requires -Source import.'
    }
    return $choice.ToLowerInvariant()
}

function Select-ImportProfile {
    if (!$profiles.Count) { throw 'Configure ImportProfiles in the trusted jump server JSON first.' }
    $name = if ($ImportProfile) { $ImportProfile } else { $env:IMPORT_PROFILE }
    $names = @($profiles.Keys | Sort-Object)
    if (!$name -and $names.Count -eq 1) { $name = $names[0] }
    $name = Get-RequiredValue $name "Import profile ($($names -join ', '))"
    if (!$profiles.ContainsKey($name)) { throw 'Unknown import profile. Check ImportProfiles in the jump server JSON.' }
    $script:ImportProfile = $name
    $spec = $profiles[$name]
    if ($spec['Artifact'] -notmatch '\.ov[af]$' -or !$spec['Artifact']) {
        throw 'Import Artifact must be the repository-relative path of an .ovf or .ova file.'
    }
    if ($spec['DiskSha256'] -and $spec['Artifact'] -match '\.ova$') {
        throw 'DiskSha256 applies only to the separate VMDK in an OVF export.'
    }
    if ($Operation -ne 'Fetch') {
        if ($spec['Firmware'] -notin @('bios','uefi','secure-uefi') -or $spec['DiskBus'] -notin @('virtio','scsi','sata')) {
            throw 'Each import profile needs Firmware (bios, uefi, secure-uefi) and DiskBus (virtio, scsi, sata).'
        }
        if (!$spec['BootDriverReady']) {
            throw 'Verify Windows can boot with the selected disk controller before setting BootDriverReady to true. QEMU does not install drivers.'
        }
    }
    [Console]::Error.WriteLine("JFrog import profile $name - firmware $($spec['Firmware']), disk bus $($spec['DiskBus']).")
    return $spec
}

function Resolve-InstallMedia([string]$Kind, [string]$LocalFile, [string]$Artifact,
                              [string]$Hash, [string]$Filename) {
    if ($LocalFile) {
        $file = Get-LocalPath $LocalFile
        if (![IO.File]::Exists($file)) { throw "Missing $Kind ISO at $file" }
        if ($Hash) { Assert-FileHash $file $Hash }
        return $file
    }
    $artifactPath = Get-RequiredValue $Artifact "$Kind ISO repository/path/file.iso"
    if ($artifactPath -notmatch '\.iso$') { throw "Expected a .iso repository path for $Kind." }
    return Get-CachedFile $artifactPath $Hash $Filename
}

function Invoke-ImportHelper([string[]]$Options) {
    $result = & $python -I -X utf8 $importHelper @Options
    if ($LASTEXITCODE -ne 0) { throw "Import preparation failed with exit code $LASTEXITCODE." }
    if (!$result) { throw 'Import preparation produced no result.' }
    return ($result -join [Environment]::NewLine) | ConvertFrom-Json
}

function Get-ImportPackage {
    $artifact = $profileSpec['Artifact']
    $extension = [IO.Path]::GetExtension($artifact).ToLowerInvariant()
    $sourceFile = Get-CachedFile $artifact $profileSpec['Sha256'] ('source' + $extension)
    if ($extension -eq '.ova') { return $sourceFile }

    # Resolve only a verified descriptor's flat, local VMDK reference. No listing or arbitrary URLs.
    [array]$files = Invoke-ImportHelper @('--source', $sourceFile, '--list-files')
    if (!$files -or $files.Count -ne 1 -or $files[0] -isnot [string] -or
        $files[0] -notmatch '^[a-z0-9_][a-z0-9_(). -]{0,164}\.vmdk\z' -or
        $files[0] -match '^(?:con|nul|aux|prn|com[0-9]|lpt[0-9]) *\.') {
        throw 'Expected one safe sibling VMDK name. See IMPORT.md for other exports.'
    }
    $diskArtifact = $artifact.Substring(0, $artifact.LastIndexOf('/') + 1) + $files[0]
    $diskFile = Get-CachedFile $diskArtifact $profileSpec['DiskSha256'] $files[0]
    # Co-locate the tiny descriptor with the hashed disk. Different releases may share
    # a descriptor with an identical name or identical content but have different disks.
    $descriptorHash = [IO.Path]::GetFileName([IO.Path]::GetDirectoryName($sourceFile))
    $descriptor = Join-Path ([IO.Path]::GetDirectoryName($diskFile)) ($descriptorHash + '.ovf')
    if (![IO.File]::Exists($descriptor)) {
        try { [IO.File]::Copy($sourceFile, $descriptor, $false) }
        catch [IO.IOException] { if (![IO.File]::Exists($descriptor)) { throw } }
    }
    Assert-FileHash $descriptor $descriptorHash
    return $descriptor
}


function Invoke-HostPreflight {
    # Resolve operator choices once. The checks and staging must use the same
    # profile, paths, credentials, tool selection and repository checksums.
    $StageTools = $true
    $VerifyMedia = $true
    $script:artifactProblem = $null
    $script:requiredCacheBytes = 0L
    $script:python = $null
    Test-PreflightPlatform
    if (![IO.File]::Exists((Join-Path $PSScriptRoot 'preflight_cluster.py'))) {
        Add-Result 'Host' 'Scripts' FAIL 'Restore preflight_cluster.py from the same release.'
    }
    if (!(Test-CacheAccess) -or $results.status -contains 'FAIL') {
        throw 'Windows host preflight failed before staging.'
    }
    if ($Source -eq 'iso') {
        $settings.WindowsSha256 = Get-Setting 'WindowsSha256' $WindowsSha256
        $settings.VirtioSha256 = Get-Setting 'VirtioSha256' $VirtioSha256
        if (!$WindowsIso) {
            $settings.WindowsArtifact = Get-RequiredValue (Get-Setting 'WindowsArtifact' $WindowsArtifact) 'Windows Server ISO repository/path/file.iso'
        }
        if (!$VirtioIso) {
            $settings.VirtioArtifact = Get-RequiredValue (Get-Setting 'VirtioArtifact' $VirtioArtifact) 'VirtIO ISO repository/path/file.iso'
        }
    }
    if ($Source -eq 'import' -or !$WindowsIso -or !$VirtioIso -or $settings['KubectlArtifact'] -or
        $settings['VirtctlArtifact'] -or (!$PythonExe -and $settings['PythonArtifact'])) {
        try { Open-ArtifactClient }
        catch {
            Add-Result 'JFrog' 'HTTPS client' FAIL (Get-MediaFailure $_)
            throw 'Artifactory preflight failed.'
        }
    }
    Initialize-PreflightTools
    if ($Source -eq 'import') { Test-ImportTools }
    # Python prompts for the actual guest sizing after it has inspected the
    # converted disk. Use the standard estimate when the operator has not set it.
    $requested = if ($DiskSize) { $DiskSize } elseif ($env:DISK_SIZE) { $env:DISK_SIZE } else { '80' }
    Test-DeploymentMedia -RequestedGiB ($requested -creplace 'Gi\z','') -PinDownloads
    Test-CacheSpace
    if ($results.status -contains 'FAIL' -or !$script:python) {
        throw 'Host or media preflight failed. Resolve the failed checks before deploying.'
    }
}

try {
    # Never pass the repository credential to Python, Kubernetes clients or kubeconfig plugins.
    $env:JFROG_ACCESS_TOKEN = $null
    if ($AccessToken) { $script:tokenText = [Net.NetworkCredential]::new('', $AccessToken).Password }
    else { $script:tokenText = $originalToken }
    if ($PSVersionTable.PSEdition -eq 'Desktop') {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    }

    if ($ReportPath) {
        if ($Operation -ne 'Deploy') { throw 'Use -ReportPath with Deploy only.' }
        $ReportPath = Get-LocalPath $ReportPath
        if (Test-Path -LiteralPath $ReportPath) { throw 'Choose a new report filename. Existing files are never overwritten.' }
    }
    $Source = Resolve-DeploymentSource
    if ($Source -eq 'import' -and !$ConfigPath) {
        $ConfigPath = Get-RequiredValue $env:JUMP_CONFIG_PATH 'Trusted jump server JSON path with ImportProfiles'
    }
    Read-JumpSettings
    $importHelper = Join-Path $PSScriptRoot 'prepare_import.py'
    $needPython = $Operation -ne 'Fetch'
    if ($Source -eq 'import') {
        $failureStep = 'Import profile, boot driver and helper'
        $profileSpec = Select-ImportProfile
        if ($profileSpec['Artifact'] -match '\.ovf$') { $needPython = $true }
        if ($needPython -and ![IO.File]::Exists($importHelper)) { throw 'Keep prepare_import.py beside this script.' }
        if ($Operation -eq 'Plan') { $qemu = Find-QemuImg }
    }
    $failureStep = 'Authentication mode, cache, scripts and kubeconfig'
    $AuthMode = Get-Setting 'AuthMode' $AuthMode 'Bearer'
    if ($AuthMode -notin @('Bearer','Basic','Anonymous')) { throw 'Choose Bearer, Basic or Anonymous authentication.' }
    $Username = Get-Setting 'Username' $Username
    $ArtifactoryUrl = Get-Setting 'ArtifactoryUrl' $ArtifactoryUrl $env:JFROG_URL
    $cacheBase = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { $HOME }
    $CacheDirectory = Get-LocalPath (Get-Setting 'CacheDirectory' $CacheDirectory (Join-Path $cacheBase 'KubeVirtJump'))
    $scriptFile = Join-Path $PSScriptRoot 'deploy.py'
    if ($Operation -ne 'Fetch' -and ![IO.File]::Exists($scriptFile)) { throw 'Keep deploy.py beside this script.' }
    if ($Kubeconfig) {
        $env:KUBECONFIG = Get-LocalPath $Kubeconfig
        if (![IO.File]::Exists($env:KUBECONFIG)) { throw 'The supplied kubeconfig file does not exist.' }
    }

    if ($Operation -eq 'Deploy') {
        . (Join-Path $PSScriptRoot 'Preflight-Media.ps1')
        Add-Result 'Host' 'Source and configuration' PASS "Resolved the $Source deployment settings."
        $failureStep = 'Windows host and media preflight'
        Invoke-HostPreflight
        $failureStep = 'Media staging and integrity'
    } else {
        $pythonArchive = $null
        if (!$PythonExe -and $settings['PythonArtifact']) {
            $pythonArchive = Get-CachedFile $settings['PythonArtifact'] $settings['PythonSha256'] 'python-embed.zip'
        }
        if ($Operation -ne 'Plan') {
            foreach ($tool in @('Kubectl','Virtctl')) {
                if ($settings[$tool + 'Artifact']) {
                    $exe = Get-CachedFile $settings[$tool + 'Artifact'] $settings[$tool + 'Sha256'] ($tool.ToLowerInvariant() + '.exe')
                    $env:PATH = [IO.Path]::GetDirectoryName($exe) + [IO.Path]::PathSeparator + $env:PATH
                }
            }
        }
    }
    if ($Source -eq 'iso' -and $Operation -ne 'Finalize') {
        $WindowsIso = Resolve-InstallMedia 'Windows Server' $WindowsIso (Get-Setting 'WindowsArtifact' $WindowsArtifact) (Get-Setting 'WindowsSha256' $WindowsSha256) 'windows.iso'
        $VirtioIso = Resolve-InstallMedia 'VirtIO' $VirtioIso (Get-Setting 'VirtioArtifact' $VirtioArtifact) (Get-Setting 'VirtioSha256' $VirtioSha256) 'virtio-win.iso'
    }
    if ($needPython -and $Operation -ne 'Deploy') {
        if ($pythonArchive) {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            $script:runtimeDir = Join-Path $CacheDirectory ('runtime-' + [Guid]::NewGuid().ToString('N'))
            [IO.Compression.ZipFile]::ExtractToDirectory($pythonArchive, $script:runtimeDir)
            $PythonExe = Join-Path $script:runtimeDir 'python.exe'
        }
        $python = Find-Python
        & $python -I -X utf8 -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)'
        if ($LASTEXITCODE -ne 0) { throw 'Python 3.9 or later is required.' }
    }
    if ($Source -eq 'import') { $package = Get-ImportPackage }
    if ($null -ne $script:http) { $script:http.Dispose(); $script:http = $null }
    $script:tokenText = $null
    if ($Operation -eq 'Fetch') {
        [Console]::Error.WriteLine('Files staged. No cluster calls made.')
        return
    }

    $arguments = @('-I','-X','utf8',$scriptFile,$Operation.ToLowerInvariant(),"--source=$Source")
    if ($NonInteractive) { $arguments += '--non-interactive' }
    if ($CreateNamespace) { $arguments += '--create-namespace' }
    if ($Source -eq 'import') {
        $failureStep = 'VMware conversion and disk integrity'
        $image = Invoke-ImportHelper @('--source', $package, '--cache-dir', $CacheDirectory, '--qemu-img', $qemu)
        if (!$image.path -or $image.sha256 -notmatch '^[a-f0-9]{64}$') { throw 'Invalid conversion result.' }
        $arguments += @("--disk-image=$($image.path)", "--disk-sha256=$($image.sha256)",
            "--firmware=$($profileSpec['Firmware'].ToLowerInvariant())", "--disk-bus=$($profileSpec['DiskBus'].ToLowerInvariant())")
    } elseif ($Operation -ne 'Finalize') {
        $arguments += @("--windows-iso=$WindowsIso","--virtio-iso=$VirtioIso")
    }
    $options = [ordered]@{
        'name'=$VMName; 'namespace'=$Namespace; 'storage-class'=$StorageClass; 'context'=$KubeContext
        'cpu'=$Cpu; 'memory'=$Memory; 'disk-size'=$DiskSize; 'timeout'=$Timeout
        'cdi-namespace'=$CdiNamespace; 'upload-proxy-url'=$UploadProxyUrl
    }
    foreach ($key in $options.Keys) {
        if ($options[$key]) { $arguments += "--$key=$($options[$key])" }
    }
    if ($Kubeconfig -and $Operation -eq 'Deploy') {
        [Console]::Error.WriteLine('Set KUBECONFIG to the same file in both VNC terminals.')
    }
    if ($Operation -eq 'Deploy') {
        Add-Result 'Host' 'Media preparation' PASS 'Prepared the selected files for local image and cluster validation.'
        $failureStep = 'Deployment preflight handoff'
        $hostChecks = [IO.Path]::GetTempFileName()
        $json = ConvertTo-Json -InputObject $results.ToArray() -Depth 5 -Compress
        [IO.File]::WriteAllText($hostChecks, $json, [Text.UTF8Encoding]::new($false))
        $arguments += "--host-checks=$hostChecks"
        if ($ReportPath) { $arguments += "--report-path=$ReportPath" }
    }
    & $python @arguments
    if ($LASTEXITCODE -ne 0) { throw "Deployment helper failed with exit code $LASTEXITCODE. Review its output." }
    if ($ReportPath -and ![IO.File]::Exists($ReportPath)) { throw 'Deployment helper did not produce the requested validation report.' }
} catch {
    # Python owns the final report once it can run. Keep its preflight verdict
    # even if a later deployment action fails. Never serialize raw exceptions.
    if ($Operation -eq 'Deploy' -and $ReportPath -and ![IO.File]::Exists($ReportPath)) {
        if (!$results.Count -or $results.status -notcontains 'FAIL') {
            Add-Result 'Host' $failureStep FAIL 'Could not complete this check. Review the local diagnostic and correct the configuration or inputs.'
        }
        try {
            $summary = New-PreflightSummary 'Resolve failed checks and repeat deployment.' $true
            Save-PreflightReport $summary $ReportPath
        } catch { Write-Warning 'Could not save the validation report. Choose a new file in a writable directory.' }
    }
    throw
} finally {
    $env:JFROG_ACCESS_TOKEN = $originalToken
    $env:PATH = $originalPath
    $env:KUBECONFIG = $originalKubeconfig
    if ($PSVersionTable.PSEdition -eq 'Desktop') { [Net.ServicePointManager]::SecurityProtocol = $originalTls }
    if ($null -ne $script:http) { $script:http.Dispose() }
    if ($hostChecks) { [IO.File]::Delete($hostChecks) }
    if ($script:runtimeDir -and [IO.Directory]::Exists($script:runtimeDir)) {
        [IO.Directory]::Delete($script:runtimeDir, $true)
    }
}
