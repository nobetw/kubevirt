#Requires -Version 5.1
# Offline integration tests. Only Python 3.9+ and PowerShell are required.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$temp = Join-Path ([IO.Path]::GetTempPath()) ('preflight test ' + [guid]::NewGuid().ToString('N'))
$null = [IO.Directory]::CreateDirectory($temp)
$runner = Join-Path $temp 'Test-WindowsPreflight.ps1'
$config = Join-Path $temp 'configuration.json'
$cache = Join-Path $temp 'private cache'
$marker = Join-Path $temp 'request.path'
$prior = @{}
foreach ($key in 'JFROG_ACCESS_TOKEN','IMPORT_PROFILE','ISO_ROOT','WAIT_SECONDS','UPLOAD_PROXY_URL','PATH','KUBECONFIG') {
    $prior[$key] = [Environment]::GetEnvironmentVariable($key)
}

function Assert-Check($Condition, [string]$Message) {
    if (!$Condition) { throw "Test failed - $Message" }
}

function Invoke-Case([int]$Expected, [hashtable]$Options) {
    $report = Join-Path $temp ([guid]::NewGuid().ToString('N') + '.json')
    $mock.Reads.Clear()
    if ([IO.File]::Exists($marker)) { [IO.File]::Delete($marker) }
    $log = (& $runner @parameters @Options -ReportPath $report 6>&1) -join [Environment]::NewLine
    $code = $LASTEXITCODE
    $raw = [IO.File]::ReadAllText($report)
    Assert-Check (!($log + $raw).Contains($mock.Token)) 'Secret exposed in console or report'
    $result = $raw | ConvertFrom-Json
    Assert-Check ($code -eq $Expected -and $result.exitCode -eq $Expected) "Expected exit $Expected, got $code. $log"
    Assert-Check (($result.passed + $result.warnings + $result.failed) -eq $result.checks.Count) 'Check totals'
    Assert-Check ($result.checks.check -contains 'Cluster contract') 'Cluster helper failed or skipped'
    Assert-Check (![IO.File]::Exists([IO.File]::ReadAllText($marker))) 'Temporary request not removed'
    Assert-Check ($env:JFROG_ACCESS_TOKEN -eq $mock.Token -and $env:PATH -eq $prior.PATH -and
                  $env:KUBECONFIG -eq $prior.KUBECONFIG) 'Caller environment not restored'
    Assert-Check (!(Get-ChildItem -LiteralPath $cache -File -Recurse |
                  Where-Object { $_.Name -match '^(preflight-)|\.(probe|partial)$' })) 'Temporary cache file left behind'
    return $result
}

try {
    $mock = @{ Token='offline-preflight-token'; Status=200; Reads=[Collections.Generic.List[string]]::new(); Free=128GB }
    $env:JFROG_ACCESS_TOKEN = $mock.Token
    $env:IMPORT_PROFILE = $env:ISO_ROOT = $env:WAIT_SECONDS = $env:UPLOAD_PROXY_URL = $null
    foreach ($name in 'Deploy-Windows.ps1','Test-WindowsPreflight.ps1','deploy.py','prepare_import.py') {
        Copy-Item -LiteralPath (Join-Path $repo "scripts/$name") -Destination $temp
    }
    # Control available bytes instead of depending on free space on a development machine.
    $source = [IO.File]::ReadAllText((Join-Path $repo 'scripts/Preflight-Media.ps1'))
    Assert-Check ($source.Contains('$drive.AvailableFreeSpace')) 'Space mock site missing'
    $source.Replace('$drive.AvailableFreeSpace','$mock.Free') | Set-Content -LiteralPath (Join-Path $temp 'Preflight-Media.ps1') -Encoding UTF8
    $payload = [byte[]]::new(65536)
    [Text.Encoding]::ASCII.GetBytes('CD001').CopyTo($payload,32769)
    $ovf = '<Envelope><VirtualSystem/><References><File id="d1" href="Disk%201.vmdk"/></References>' +
           '<DiskSection><Disk fileRef="d1"/></DiskSection></Envelope>'
    $mock.Files = @{
        'generic-local/windows/Windows%20Server%202025.iso'=$payload.Clone()
        'generic-local/drivers/virtio-win-0.1.302.iso'=$payload
        'vm-exports-local/ws01/v1/ws01.ova'=[Text.Encoding]::ASCII.GetBytes('OVA')
        'vm-exports-local/ws02/v1/ws02.ovf'=[Text.Encoding]::ASCII.GetBytes($ovf)
        'vm-exports-local/ws02/v1/Disk%201.vmdk'=[Text.Encoding]::ASCII.GetBytes('VMDK')
    }
    $payload[50000] = 1
    # Only replace the transport on the temporary copy. Keep real request
    # construction, auth, SHA-256 validation, OVF parsing and ISO Plan.
    $transport = @'
    $script:http | Add-Member -MemberType ScriptMethod -Name GetAsync -Force -Value {
        param([string]$url,$option)
        if ($env:JFROG_ACCESS_TOKEN -or $this.DefaultRequestHeaders.Authorization.Parameter -ne $mock.Token -or
            $this.DefaultRequestHeaders.Authorization.Scheme -ne 'Bearer' -or
            $option.ToString() -ne 'ResponseHeadersRead') { throw 'Unexpected request' }
        $key = $url -creplace '^https://artifactory\.example\.invalid/artifactory/(api/storage/)?',''
        if (!$mock.Files.ContainsKey($key)) { throw 'Unexpected URL' }
        $response = [Net.Http.HttpResponseMessage]::new([Net.HttpStatusCode]$mock.Status)
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $digest = [BitConverter]::ToString($sha.ComputeHash($mock.Files[$key])).Replace('-','') }
        finally { $sha.Dispose() }
        if ($url.Contains('/api/storage/')) {
            $response.Content = [Net.Http.StringContent]::new('{"checksums":{"sha256":"' + $digest + '"}}')
        } else {
            $mock.Reads.Add($key)
            $response.Content = [Net.Http.ByteArrayContent]::new($mock.Files[$key])
            $response.Headers.Add('X-Checksum-Sha256',$digest)
        }
        $task = [Threading.Tasks.TaskCompletionSource[Net.Http.HttpResponseMessage]]::new()
        $task.SetResult($response)
        return $task.Task
    }
'@
    $site = '$script:http.Timeout ='
    $common = [IO.File]::ReadAllText((Join-Path $repo 'scripts/JumpServer.Common.ps1'))
    Assert-Check ($common.Contains($site)) 'HTTP mock site missing'
    $common = $common.Replace($site, $transport + [Environment]::NewLine + $site)
    $common += [Environment]::NewLine + 'function Find-QemuImg { Join-Path $PSScriptRoot "qemu-probe.ps1" }'
    $common | Set-Content -LiteralPath (Join-Path $temp 'JumpServer.Common.ps1') -Encoding UTF8
    @'
if ($args[0] -eq '--version') { 'qemu-img version 10.0.0' }
elseif ($args[0] -eq '--help') { 'Supported formats: qcow2 vmdk' }
else { exit 1 }
exit 0
'@ | Set-Content -LiteralPath (Join-Path $temp 'qemu-probe.ps1') -Encoding UTF8
    @'
import json, os, sys
from pathlib import Path
assert not os.environ.get("JFROG_ACCESS_TOKEN")
assert Path(os.environ["KUBECONFIG"]).name == "test.kubeconfig"
q = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert q["source"] in ("both", "iso", "import") and q["context"] == "lab"
assert (q["storageClass"],q["cdiNamespace"],q["vmName"]) == ("csi","cdi","ws01")
assert (q["isoNamespace"],q["importNamespace"]) == ("fresh","migrate")
assert (q["cpu"],q["memory"],q["diskSize"],q["timeout"]) == (4,8,32,10)
assert q["createNamespace"] is True and not q["uploadProxyUrl"]
assert q["windowsBytes"] == q["virtioBytes"] and q["windowsBytes"] in (0, 65536)
if q["source"] == "both": assert q["windowsBytes"] == 65536
if q["source"] == "import": assert q["windowsBytes"] == 0
Path(__file__).with_name("request.path").write_text(sys.argv[1],encoding="utf-8")
print(json.dumps([dict(scope="Cluster",check="Cluster contract",status="WARN",message="offline-preflight-token")]))
'@ | Set-Content -LiteralPath (Join-Path $temp 'preflight_cluster.py') -Encoding UTF8
    $kube = Join-Path $temp 'test.kubeconfig'
    [IO.File]::WriteAllText($kube,'offline')
    $parameters = @{ConfigPath=$config; NonInteractive=$true; Kubeconfig=$kube; KubeContext='lab'; StorageClass='csi'
        Cpu=4; Memory='8Gi'; DiskSize='32Gi'; VMName='ws01'; IsoNamespace='fresh'; ImportNamespace='migrate'
        CdiNamespace='cdi'; CreateNamespace=$true; TimeoutSeconds=10}
    $example = Get-Content -LiteralPath (Join-Path $repo 'examples/jump-server.example.json') -Raw | ConvertFrom-Json
    $example.CacheDirectory = $cache
    $example.ImportProfiles.'ws01-ova'.BootDriverReady = $true
    $example.ImportProfiles.'ws02-ovf'.BootDriverReady = $true
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    $both = Invoke-Case 0 @{}
    Assert-Check ($both.source -eq 'both' -and $mock.Reads.Count -eq 5 -and
                  $both.checks.check -contains 'ws02-ovf VMDK') 'Both sources and OVF sibling'
    Assert-Check (!(Get-ChildItem -LiteralPath $cache -Recurse -File)) 'Default checks staged media'
    $one = Invoke-Case 2 @{Source='import'; ImportProfile='ws01-ova'; FailOnWarning=$true}
    Assert-Check (!$one.failed -and $mock.Reads.Count -eq 1 -and $mock.Reads[0].EndsWith('.ova')) 'Profile selection'
    $mock.Free = 1GB
    $low = Invoke-Case 1 @{Source='import'; ImportProfile='ws01-ova'; VerifyMedia=$true}
    Assert-Check (@($low.checks | Where-Object { $_.check -eq 'Cache space' -and $_.status -eq 'FAIL' }).Count -eq 1 -and
                  $mock.Reads.Count -eq 1) 'Low cache space must block staging'
    $mock.Free = 128GB
    $iso = Invoke-Case 0 @{Source='iso'; VerifyMedia=$true}
    Assert-Check ($iso.verifyMedia -and $iso.checks.check -contains 'Local plan' -and
                  @(Get-ChildItem -LiteralPath $cache -Filter '*.iso' -Recurse).Count -eq 2) 'Real ISO plan'
    $mock.Status = 401
    $auth = Invoke-Case 1 @{Source='iso'; VerifyMedia=$true}
    Assert-Check ($auth.checks.message -match 'HTTP 401') 'Unauthorized JFrog read'
    $mock.Status = 200
    $null = & $runner @parameters -Source iso -ReportPath $kube 6>&1
    Assert-Check ($LASTEXITCODE -eq 1 -and [IO.File]::ReadAllText($kube) -eq 'offline') 'Report must never overwrite files'
    $example.ImportProfiles.'ws02-ovf'.BootDriverReady = $false
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    $blocked = Invoke-Case 1 @{Source='import'; ImportProfile='ws02-ovf'}
    Assert-Check ($blocked.checks.message -match 'BootDriverReady' -and $mock.Reads.Count -eq 2) 'Driver failure and disk probe'
    $mock.Files['vm-exports-local/ws02/v1/ws02.ovf'] = [Text.Encoding]::ASCII.GetBytes($ovf.Replace('Disk%201','../other'))
    $unsafe = Invoke-Case 1 @{Source='import'; ImportProfile='ws02-ovf'}
    Assert-Check ($unsafe.checks.message -match 'safe sibling' -and $mock.Reads.Count -eq 1) 'Refuse unsafe OVF references'
    # The cluster stub never executes the placeholder file. Exercise the shared
    # tool download, digest check, cache reuse and PATH restoration.
    $example.KubectlArtifact = 'tools-local/kubectl.exe'
    $mock.Files[$example.KubectlArtifact] = [Text.Encoding]::ASCII.GetBytes('test fixture')
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $example.KubectlSha256 = [BitConverter]::ToString($sha.ComputeHash($mock.Files[$example.KubectlArtifact])).Replace('-','') }
    finally { $sha.Dispose() }
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    $staged = Invoke-Case 0 @{Source='iso'; StageTools=$true}
    Assert-Check ($staged.checks.check -contains 'Kubectl' -and
                  @(Get-ChildItem -LiteralPath $cache -Filter kubectl.exe -Recurse).Count -eq 1) 'Pinned tool staging'
    $cached = Invoke-Case 0 @{Source='iso'}
    Assert-Check ($cached.checks.check -contains 'Kubectl') 'Verified tool reuse'
    Write-Host 'Preflight integration checks passed.'
} finally {
    foreach ($key in $prior.Keys) { [Environment]::SetEnvironmentVariable($key,$prior[$key]) }
    [IO.Directory]::Delete($temp,$true)
}
