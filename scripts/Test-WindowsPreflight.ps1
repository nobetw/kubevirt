#Requires -Version 5.1
<#
.SYNOPSIS
Check Windows jump server, JFrog and KubeVirt deployment readiness.
.DESCRIPTION
Run from the extracted project with a trusted jump JSON and kubeconfig.
Checks both sources by default. Does not deploy, upload, or edit cluster resources.
-StageTools downloads missing pinned tools. -VerifyMedia explicitly enables
full local downloads and conversion using Deploy-Windows.ps1 -Operation Plan.
Exit 1 on failure, 2 on warnings only with -FailOnWarning, otherwise 0.
.EXAMPLE
.\scripts\Test-WindowsPreflight.ps1 -ConfigPath "$HOME\jump-server.json" -StorageClass longhorn -KubeContext rke2-lab
.EXAMPLE
.\scripts\Test-WindowsPreflight.ps1 -Source import -ImportProfile ws01-ova -DiskSize 120 -StorageClass longhorn -VerifyMedia
#>
[CmdletBinding()]
param(
    [ValidateSet('both','iso','import')][string]$Source = 'both',
    [string]$ConfigPath = $env:JUMP_CONFIG_PATH,
    [string]$ImportProfile = $env:IMPORT_PROFILE,
    [securestring]$AccessToken,
    [string]$WindowsIso, [string]$VirtioIso,
    [string]$CacheDirectory, [string]$PythonExe,
    [string]$Kubeconfig, [string]$KubeContext = $env:KUBE_CONTEXT,
    [string]$StorageClass = $env:STORAGE_CLASS,
    [Alias('Name')][string]$VMName = $env:VM_NAME,
    [string]$Namespace = $env:VM_NAMESPACE,
    [string]$IsoNamespace, [string]$ImportNamespace,
    [string]$CdiNamespace = $env:CDI_NAMESPACE,
    [string]$UploadProxyUrl = $env:UPLOAD_PROXY_URL,
    [string]$Cpu = $env:CPU, [string]$Memory = $env:MEMORY, [string]$DiskSize = $env:DISK_SIZE,
    [ValidateRange(3,300)][int]$TimeoutSeconds = 15,
    [switch]$CreateNamespace, [switch]$StageTools, [switch]$VerifyMedia,
    [switch]$NonInteractive, [switch]$FailOnWarning,
    [string]$ReportPath
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$results = [Collections.Generic.List[object]]::new()
$settings = @{}
$profiles = @{}
$script:http = $null
$script:baseUrl = $null
$script:runtimeDir = $null
$script:tokenText = $null
$script:windowsBytes = 0L
$script:virtioBytes = 0L
$script:requiredCacheBytes = 0L
$originalToken = $env:JFROG_ACCESS_TOKEN
$originalPath = $env:PATH
$originalKubeconfig = $env:KUBECONFIG
$originalTls = [Net.ServicePointManager]::SecurityProtocol
$importHelper = Join-Path $PSScriptRoot 'prepare_import.py'
$clusterHelper = Join-Path $PSScriptRoot 'preflight_cluster.py'
$deployment = Join-Path $PSScriptRoot 'Deploy-Windows.ps1'
$python = $null
$Source = $Source.ToLowerInvariant()

function Test-InputValues {
    $valid = $true
    $labels = @{ 'VM name'=$VMName; 'CDI namespace'=$CdiNamespace }
    if ($Source -ne 'import') { $labels['ISO namespace'] = $IsoNamespace }
    if ($Source -ne 'iso') { $labels['Import namespace'] = $ImportNamespace }
    foreach ($key in $labels.Keys) {
        $limit = if ($key -eq 'VM name') { 45 } else { 63 }
        if ($labels[$key].Length -gt $limit -or $labels[$key] -cnotmatch '^[a-z0-9]([a-z0-9-]*[a-z0-9])?\z') {
            Add-Result 'Input' $key FAIL "Use a lowercase DNS label up to $limit characters."
            $valid = $false
        }
    }
    if (!$StorageClass -or $StorageClass.Length -gt 253 -or
        $StorageClass -cnotmatch '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\z') {
        Add-Result 'Input' 'StorageClass' FAIL 'Supply the exact StorageClass with -StorageClass or STORAGE_CLASS.'
        $valid = $false
    }
    if ($Cpu -notmatch '^[1-9][0-9]{0,8}\z' -or $Memory -notmatch '^[1-9][0-9]{0,8}\z' -or
        [int]$Memory -lt 2 -or $DiskSize -notmatch '^[1-9][0-9]{0,8}\z') {
        Add-Result 'Input' 'VM size' FAIL 'Use whole positive numbers of vCPUs and GiB, with at least 2 GiB memory.'
        $valid = $false
    } elseif ($Source -ne 'import' -and [int]$DiskSize -lt 32) {
        Add-Result 'ISO' 'OS disk' FAIL 'A fresh installation requires at least 32 GiB.'
    }
    if ($Source -eq 'iso' -and $ImportProfile) {
        Add-Result 'Input' 'Source' FAIL 'Remove ImportProfile and clear IMPORT_PROFILE for an ISO deployment.'
    }
    if ($Source -eq 'import' -and ($WindowsIso -or $VirtioIso)) {
        Add-Result 'Input' 'Source' FAIL 'Remove ISO paths when checking an import only.'
    }
    if ($UploadProxyUrl) {
        $uri = $UploadProxyUrl -as [Uri]
        if (!$uri -or !$uri.IsAbsoluteUri -or $uri.Scheme -ne 'https' -or !$uri.Host -or
            $uri.UserInfo -or $uri.Query -or $uri.Fragment) {
            Add-Result 'Input' 'Upload proxy' FAIL 'Use an HTTPS endpoint without credentials, query or fragment.'
            $valid = $false
        }
    }
    if ($Source -ne 'import' -and $env:ISO_ROOT) {
        Add-Result 'ISO' 'ISO_ROOT' WARN 'Deployment restricts both ISO paths to ISO_ROOT. Check the cache path or clear this runner setting.'
    }
    if ($valid) {
        Add-Result 'Input' 'VM size' PASS "$VMName with $Cpu vCPU, $Memory GiB RAM and $DiskSize GiB OS disk on $StorageClass."
    }
    return $valid
}

function Test-ClusterAccess {
    if (!$python -or !$script:clientsReady -or !$validInputs -or !$kubeReady -or ![IO.File]::Exists($clusterHelper)) {
        Add-Result 'Cluster' 'Checks incomplete' FAIL 'Resolve the input, kubeconfig or tool failures before checking RKE2.'
        return
    }
    $request = [ordered]@{
        source=$Source; context=$KubeContext; storageClass=$StorageClass; cdiNamespace=$CdiNamespace
        uploadProxyUrl=$UploadProxyUrl; isoNamespace=$IsoNamespace; importNamespace=$ImportNamespace
        vmName=$VMName; cpu=[int]$Cpu; memory=[int]$Memory; diskSize=[int]$DiskSize
        windowsBytes=$script:windowsBytes; virtioBytes=$script:virtioBytes
        createNamespace=[bool]$CreateNamespace; timeout=$TimeoutSeconds
    }
    $requestFile = $null
    try {
        Write-Host 'Checking RKE2 access, permissions, KubeVirt, CDI and storage...'
        $requestFile = [IO.Path]::GetTempFileName()
        [IO.File]::WriteAllText($requestFile, ($request | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
        $data = & $python -I -B -X utf8 $clusterHelper $requestFile 2>$null
        if ($LASTEXITCODE -ne 0 -or !$data) { throw 'helper' }
        $checks = @(($data -join [Environment]::NewLine) | ConvertFrom-Json)
        if (!$checks.Count) { throw 'empty' }
        foreach ($item in $checks) {
            Add-Result $item.scope $item.check $item.status $item.message
        }
    } catch {
        Add-Result 'Cluster' 'Checks incomplete' FAIL 'Could not read cluster results. Check the temporary directory, Python, preflight_cluster.py and client executables.'
    } finally {
        if ($requestFile) { [IO.File]::Delete($requestFile) }
    }
}

function Test-FullPlan([string]$Kind, [string]$ProfileName) {
    $target = if ($Kind -eq 'iso') { $IsoNamespace } else { $ImportNamespace }
    $label = if ($Kind -eq 'iso') { 'ISO' } else { "Import $ProfileName" }
    $plan = @{
        Operation='Plan'; Source=$Kind; ConfigPath=$ConfigPath; NonInteractive=$true
        CacheDirectory=$CacheDirectory; PythonExe=$python; VMName=$VMName; Namespace=$target
        StorageClass=$StorageClass; Cpu=$Cpu; Memory=$Memory; DiskSize=$DiskSize
        CdiNamespace=$CdiNamespace; KubeContext=$KubeContext; UploadProxyUrl=$UploadProxyUrl
    }
    if ($Kind -eq 'iso') {
        $plan.WindowsIso = $WindowsIso
        $plan.VirtioIso = $VirtioIso
    } else { $plan.ImportProfile = $ProfileName }
    if ($script:tokenText) {
        $plan.AccessToken = [Net.NetworkCredential]::new('', $script:tokenText).SecurePassword
    }
    $priorProfile = $env:IMPORT_PROFILE
    try {
        $env:IMPORT_PROFILE = $null
        Write-Host "Running the local plan for $label. Downloads and conversion can take time."
        $json = & $deployment @plan
        $objects = ($json -join [Environment]::NewLine) | ConvertFrom-Json
        $count = if ($Kind -eq 'iso') { 4 } else { 2 }
        if ($objects.items.Count -ne $count -or $objects.items[-1].kind -ne 'VirtualMachine') { throw 'plan' }
        Add-Result $label 'Local plan' PASS 'Verified the full media and generated the requested VM definition without deploying.'
    } catch {
        Add-Result $label 'Local plan' FAIL 'Plan failed. Check the media digest, disk size and conversion output. Run Deploy-Windows.ps1 -Operation Plan for details.'
    } finally { $env:IMPORT_PROFILE = $priorProfile }
}

try {
    $env:JFROG_ACCESS_TOKEN = $null
    $script:tokenText = if ($AccessToken) { [Net.NetworkCredential]::new('', $AccessToken).Password } else { $originalToken }
    if ($PSVersionTable.PSEdition -eq 'Desktop') {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    }
    . (Join-Path $PSScriptRoot 'JumpServer.Common.ps1')
    . (Join-Path $PSScriptRoot 'Preflight-Media.ps1')
    Write-Host "Windows deployment preflight ($Source)"
    Test-PreflightPlatform
    $companions = @($clusterHelper, $deployment, (Join-Path $PSScriptRoot 'deploy.py'))
    if ($Source -ne 'iso') { $companions += $importHelper }
    foreach ($file in $companions) {
        if (![IO.File]::Exists($file)) {
            Add-Result 'Host' 'Scripts' FAIL ("Restore {0} from the same release." -f [IO.Path]::GetFileName($file))
        }
    }
    if (!$VMName) { $VMName = if ($Source -eq 'import') { 'ws-import' } else { 'ws01' } }
    if (!$CdiNamespace) { $CdiNamespace = 'cdi' }
    if (!$IsoNamespace) { $IsoNamespace = if ($Namespace) { $Namespace } else { 'winlab' } }
    if (!$ImportNamespace) { $ImportNamespace = if ($Namespace) { $Namespace } else { 'winimport' } }
    if (!$StorageClass -and !$NonInteractive) { $StorageClass = (Read-Host 'RKE2 StorageClass').Trim() }
    if (!$Cpu) { $Cpu = '2' }
    if (!$Memory) { $Memory = '8' }
    if (!$DiskSize) { $DiskSize = '80' }
    $Memory = $Memory -creplace 'Gi\z',''
    $DiskSize = $DiskSize -creplace 'Gi\z',''
    $validInputs = Test-InputValues
    $localOnly = $Source -eq 'iso' -and $WindowsIso -and $VirtioIso -and !$ConfigPath
    if (!$ConfigPath -and !$localOnly) { $ConfigPath = Join-Path $HOME 'jump-server.json' }
    $configReady = $true
    try {
        Read-JumpSettings
        $AuthMode = Get-Setting 'AuthMode' '' 'Bearer'
        if ($AuthMode -notin 'Bearer','Basic','Anonymous') { throw 'Use Bearer, Basic or Anonymous authentication.' }
        $Username = Get-Setting 'Username' ''
        $ArtifactoryUrl = Get-Setting 'ArtifactoryUrl' '' $env:JFROG_URL
        if (!$localOnly) { Add-Result 'Host' 'Jump configuration' PASS 'Read the trusted jump server JSON.' }
        if ($Source -eq 'import' -and !$ImportProfile -and $profiles.Count -gt 1) {
            Add-Result 'Import' 'Profile selection' WARN 'Checking every configured profile. Supply one profile name for unattended deployment.'
        }
    } catch {
        $configReady = $false
        $settings.Clear()
        $profiles.Clear()
        Add-Result 'Host' 'Jump configuration' FAIL (Get-MediaFailure $_)
    }
    $kubeReady = $true
    if ($Kubeconfig) {
        $env:KUBECONFIG = Get-LocalPath $Kubeconfig
        if (![IO.File]::Exists($env:KUBECONFIG)) {
            $kubeReady = $false
            Add-Result 'Cluster' 'Kubeconfig' FAIL 'The specified kubeconfig does not exist. No fallback context was used.'
        }
    }
    $cacheBase = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { $HOME }
    $CacheDirectory = Get-LocalPath (Get-Setting 'CacheDirectory' $CacheDirectory (Join-Path $cacheBase 'KubeVirtJump'))
    $cacheReady = Test-CacheAccess
    $script:clientsReady = $true
    $usesJFrog = $Source -ne 'iso' -or !$WindowsIso -or !$VirtioIso -or
        $settings['KubectlArtifact'] -or $settings['VirtctlArtifact'] -or (!$PythonExe -and $settings['PythonArtifact'])
    $script:artifactProblem = $null
    if ($configReady -and $usesJFrog) {
        try {
            if (!$ArtifactoryUrl) { throw 'Set ArtifactoryUrl in the trusted jump server JSON or supply JFROG_URL.' }
            Open-ArtifactClient
            $script:http.Timeout = [TimeSpan]::FromSeconds($TimeoutSeconds)
        } catch {
            Add-Result 'JFrog' 'HTTPS client' FAIL (Get-MediaFailure $_)
            $script:artifactProblem = 'Resolve the JFrog client failure before checking file access.'
            $script:NonInteractive = $true
        }
    }
    Initialize-PreflightTools
    if ($Source -ne 'iso') { Test-ImportTools }
    if ($configReady) {
        Test-DeploymentMedia
        if ($cacheReady) { Test-CacheSpace }
    }
    if ($null -ne $script:http) { $script:http.Dispose(); $script:http = $null }
    if ($VerifyMedia) {
        if (@($results | Where-Object { $_.status -eq 'FAIL' }).Count) {
            Add-Result 'Media' 'Local plan' WARN 'Skipped full downloads and conversion until the preceding failures are resolved.'
        } else {
            if ($Source -ne 'import') { Test-FullPlan 'iso' '' }
            if ($Source -ne 'iso') {
                foreach ($name in ($profiles.Keys | Sort-Object)) {
                    if (!$ImportProfile -or $ImportProfile -eq $name) { Test-FullPlan 'import' $name }
                }
            }
        }
    }
    Test-ClusterAccess
} catch {
    Add-Result 'Preflight' 'Incomplete' FAIL ("Unexpected error at {0} line {1}. Check script versions and access to the selected files." -f
        [IO.Path]::GetFileName($_.InvocationInfo.ScriptName), $_.InvocationInfo.ScriptLineNumber)
} finally {
    $env:JFROG_ACCESS_TOKEN = $originalToken
    $env:PATH = $originalPath
    $env:KUBECONFIG = $originalKubeconfig
    if ($PSVersionTable.PSEdition -eq 'Desktop') { [Net.ServicePointManager]::SecurityProtocol = $originalTls }
    if ($null -ne $script:http) { $script:http.Dispose() }
    $script:tokenText = $null
    if ($script:runtimeDir -and [IO.Directory]::Exists($script:runtimeDir)) {
        try { [IO.Directory]::Delete($script:runtimeDir, $true) }
        catch { Add-Result 'Host' 'Cleanup' WARN 'Could not remove the temporary Python directory in the private cache.' }
    }
}

$limits = 'Confirm available backend capacity, scheduling, Windows boot, licensing, drivers and recovery in a pilot.'
if (!$VerifyMedia) {
    $limits = 'Run Plan to verify full downloads, ISO signatures, export contents and virtual disk size. ' + $limits
}
$summary = New-PreflightSummary $limits ([bool]$VerifyMedia) ([bool]$FailOnWarning)
$code = $summary.exitCode
Write-Host "Preflight complete. $($summary.passed) passed, $($summary.warnings) warnings, $($summary.failed) failed."
Write-Host $limits
if ($ReportPath) {
    try {
        Save-PreflightReport $summary $ReportPath
        Write-Host 'Wrote the JSON preflight report.'
    } catch {
        Write-Host '[FAIL] Choose a new report filename in an existing writable directory.' -ForegroundColor Red
        $code = 1
    }
}
exit $code
