#Requires -Version 5.1
# Offline integration checks. Requires installed Python 3.9+. No repository or cluster calls.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
Add-Type -AssemblyName System.Net.Http
$repo = Split-Path -Parent $PSScriptRoot
$temp = Join-Path ([IO.Path]::GetTempPath()) ('jump test ' + [guid]::NewGuid().ToString('N'))
$null = [IO.Directory]::CreateDirectory($temp)
$beforeToken = $env:JFROG_ACCESS_TOKEN
$priorRoot = $env:ISO_ROOT
$priorSource = $env:DEPLOYMENT_SOURCE
$priorProfile = $env:IMPORT_PROFILE

function Assert-Check($Value, [string]$Reason) {
    if (!$Value) { throw "Test failed - $Reason" }
}

function Assert-Rejected([scriptblock]$Action, [string]$Expected) {
    try { & $Action } catch {
        if ($_.Exception.Message -match $Expected) { return }
        throw
    }
    throw "Expected refusal matching $Expected."
}

function Read-Host([string]$Prompt) {
    if ($Prompt -like 'Choose source*') {
        $mock.SourcePrompts++
        return $mock.SourceChoice
    }
    if ($Prompt -like 'Import profile*') {
        $mock.ProfilePrompts++
        return 'ws01-ova'
    }
    throw "Unexpected interactive prompt under test: $Prompt"
}

try {
    $env:JFROG_ACCESS_TOKEN = 'offline-test-token'
    $env:ISO_ROOT = $null
    $env:DEPLOYMENT_SOURCE = $null
    $env:IMPORT_PROFILE = $null
    $storage = Join-Path $temp 'media'
    $config = Join-Path $temp 'test.json'
    $wrapper = Join-Path $temp 'Deploy-Windows.ps1'
    $mock = @{ Calls = 0; Status = 200; Scheme = 'Bearer'; Credential = 'offline-test-token' }
    $payload = [byte[]]::new(65536)
    [Text.Encoding]::ASCII.GetBytes('CD001').CopyTo($payload, 32769)
    $mock.Win = $payload.Clone()
    $payload[50000] = 5
    $mock.Drv = $payload.Clone()
    $sha = [Security.Cryptography.SHA256]::Create()
    $mock.WinHash = [BitConverter]::ToString($sha.ComputeHash($mock.Win)).Replace('-', '')
    $mock.DrvHash = [BitConverter]::ToString($sha.ComputeHash($mock.Drv)).Replace('-', '')
    $mock.Files = @{
        'generic-local/windows/Windows%20Server%202025.iso' = $mock.Win
        'generic-local/drivers/virtio-win-0.1.302.iso' = $mock.Drv
        'vm-exports-local/ws01/v1/ws01.ova' = [Text.Encoding]::ASCII.GetBytes('OVA sample')
        'vm-exports-local/ws02/v1/ws02.ovf' = [Text.Encoding]::ASCII.GetBytes('OVF sample')
        'vm-exports-local/ws02/v1/Disk%201.vmdk' = [Text.Encoding]::ASCII.GetBytes('VMDK sample')
    }
    $mock.Digests = @{}
    foreach ($key in $mock.Files.Keys) {
        $mock.Digests[$key] = [BitConverter]::ToString($sha.ComputeHash($mock.Files[$key])).Replace('-', '')
    }
    $sha.Dispose()
    $example = Get-Content -LiteralPath (Join-Path $repo 'examples/jump-server.example.json') -Raw | ConvertFrom-Json
    $example.CacheDirectory = $storage
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    # Replace HttpClient's network method on a temporary copy, preserving actual auth,
    # response handling, cryptographic checks, file operations and the Python plan.
    $fakeTransport = @'
    $script:http | Add-Member -MemberType ScriptMethod -Name GetAsync -Force -Value {
        param([string]$url, $option)
        $mock.Calls++
        if ($env:JFROG_ACCESS_TOKEN) { throw 'Secret inherited.' }
        if ($this.DefaultRequestHeaders.Authorization.Scheme -ne $mock.Scheme -or
            $this.DefaultRequestHeaders.Authorization.Parameter -ne $mock.Credential) { throw 'Unexpected auth.' }
        if ($option.ToString() -ne 'ResponseHeadersRead' -or
            !$this.DefaultRequestHeaders.Contains('X-JFrog-Download-Redirect-To')) { throw 'Unexpected request.' }
        $response = [Net.Http.HttpResponseMessage]::new([Net.HttpStatusCode]$mock.Status)
        $key = $url -creplace '^https://artifactory\.example\.invalid/artifactory/(api/storage/)?', ''
        if (!$mock.Files.ContainsKey($key)) { throw 'Unexpected URL.' }
        if ($url.Contains('/api/storage/')) {
            $digest = $mock.Digests[$key]
            $response.Content = [Net.Http.StringContent]::new('{"checksums":{"sha256":"' + $digest + '"}}')
        } else { $response.Content = [Net.Http.ByteArrayContent]::new($mock.Files[$key]) }
        $completion = [Threading.Tasks.TaskCompletionSource[Net.Http.HttpResponseMessage]]::new()
        $completion.SetResult($response)
        return $completion.Task
    }
'@
    Copy-Item -LiteralPath (Join-Path $repo 'scripts/Deploy-Windows.ps1') -Destination $wrapper
    $source = Get-Content -LiteralPath (Join-Path $repo 'scripts/JumpServer.Common.ps1') -Raw
    $marker = '$script:http.Timeout ='
    Assert-Check ($source.Contains($marker)) 'HTTP mock site missing'
    $source += [Environment]::NewLine + 'function Find-QemuImg { Join-Path $PSScriptRoot "qemu-probe.ps1" }'
    $source.Replace($marker, $fakeTransport + [Environment]::NewLine + $marker) |
        Set-Content -LiteralPath (Join-Path $temp 'JumpServer.Common.ps1') -Encoding UTF8
    @'
if ($args[0] -eq '--version') { 'qemu-img version 10.0.0' }
elseif ($args[0] -eq '--help') { 'Supported formats: qcow2 vmdk' }
else { exit 1 }
exit 0
'@ | Set-Content -LiteralPath (Join-Path $temp 'qemu-probe.ps1') -Encoding UTF8
    $mock.Free = 128GB
    $media = [IO.File]::ReadAllText((Join-Path $repo 'scripts/Preflight-Media.ps1'))
    $media.Replace('$drive.AvailableFreeSpace','$mock.Free') | Set-Content -LiteralPath (Join-Path $temp 'Preflight-Media.ps1') -Encoding UTF8
    Copy-Item -LiteralPath (Join-Path $repo 'scripts/preflight_cluster.py') -Destination $temp
    Copy-Item -LiteralPath (Join-Path $repo 'scripts/deploy.py') -Destination $temp
    $parameters = @{ConfigPath=$config; NonInteractive=$true; VMName='win-test'; Namespace='lab'; Cpu='4'
                    StorageClass='csi'; Memory='16'; DiskSize='100'}
    $json = & $wrapper @parameters -Operation Plan
    $plan = ($json -join [Environment]::NewLine) | ConvertFrom-Json
    Assert-Check ($mock.Calls -eq 4 -and $plan.items.Count -eq 4) 'metadata, downloads, plan'
    Assert-Check ($plan.items[3].spec.template.spec.domain.cpu.cores -eq 4) 'CPU override'
    Assert-Check ($env:JFROG_ACCESS_TOKEN -eq 'offline-test-token') 'restore caller environment'
    $pins = @{WindowsSha256=$mock.WinHash; VirtioSha256=$mock.DrvHash}
    & $wrapper @parameters @pins -Operation Fetch
    Assert-Check ($mock.Calls -eq 4) 'pinned cache must work without requests'
    $mock.Scheme = 'Basic'
    $mock.Credential = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes('reader:offline-test-token'))
    & $wrapper @parameters -Operation Fetch -AuthMode Basic -Username reader
    Assert-Check ($mock.Calls -eq 6) 'Basic token and metadata-only cache check'
    $mock.Scheme = 'Bearer'
    $mock.Credential = 'offline-test-token'
    Assert-Rejected { & $wrapper @parameters -Operation Fetch -WindowsSha256 ('0' * 64) } 'SHA-256 mismatch'
    Assert-Check (!(Get-ChildItem -LiteralPath $storage -Recurse -Filter '*.partial')) 'partial file cleanup'
    $mock.Status = 302
    Assert-Rejected { & $wrapper @parameters -Operation Fetch } 'redirected'
    $mock.Status = 401
    Assert-Rejected { & $wrapper @parameters -Operation Fetch } 'HTTP 401'
    Assert-Rejected { & $wrapper @parameters -Operation Fetch -WindowsArtifact '../wrong.iso' } 'path segment'
    Assert-Rejected { & $wrapper @parameters -Operation Fetch -ArtifactoryUrl 'http://example.invalid' } 'HTTPS'
    $example.KubectlArtifact = 'generic-local/kubectl.exe'
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    Assert-Rejected { & $wrapper @parameters -Operation Fetch } 'approved SHA-256'
    Assert-Check ($env:JFROG_ACCESS_TOKEN -eq 'offline-test-token') 'cleanup after failed download'
    # Exercise both JFrog input layouts and argument handoff without invoking QEMU or Kubernetes.
    $example.KubectlArtifact = ''
    $mock.Status = 200
    $mock.Calls = 0
    $example.QemuImgExe = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    $env:DEPLOYMENT_SOURCE = 'import'
    Assert-Rejected { & $wrapper @parameters -Operation Fetch } 'Missing Import profile'
    Assert-Rejected { & $wrapper @parameters -Operation Fetch -ImportProfile '../invalid' } 'Unknown import profile'
    $env:IMPORT_PROFILE = 'ws01-ova'
    Assert-Rejected { & $wrapper @parameters -Operation Finalize } 'only to fresh ISO'
    Assert-Rejected { & $wrapper @parameters -Operation Fetch -Source iso } 'requires -Source import'
    Assert-Rejected { & $wrapper @parameters -Operation Plan } 'BootDriverReady'
    Assert-Rejected { & $wrapper @parameters -Operation Fetch -WindowsArtifact 'repo/test.iso' } 'Remove ISO arguments'
    Assert-Check ($mock.Calls -eq 0) 'invalid requests fail before downloads'
    & $wrapper @parameters -Operation Fetch
    Assert-Check ($mock.Calls -eq 2) 'OVA fetch only reads the archive and metadata'
    $ova = $example.ImportProfiles.'ws01-ova'
    $ovf = $example.ImportProfiles.'ws02-ovf'
    $ova.BootDriverReady = $true
    $ovf.BootDriverReady = $true
    $ova.Sha256 = $mock.Digests[$ova.Artifact]
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    @'
import sys, json, os
from pathlib import Path
assert not os.environ.get('JFROG_ACCESS_TOKEN')
args = sys.argv[1:]
source = Path(args[args.index('--source')+1])
if '--list-files' in args:
    assert source.read_bytes() == b'OVF sample'
    print(json.dumps(['Disk 1.vmdk']))
else:
    assert Path(args[args.index('--qemu-img')+1]).is_absolute()
    if source.suffix == '.ovf':
        assert source.with_name('Disk 1.vmdk').read_bytes() == b'VMDK sample'
    else:
        assert source.read_bytes() == b'OVA sample'
    disk = Path(args[args.index('--cache-dir')+1]) / 'import disk.qcow2'
    print(json.dumps(dict(path=str(disk), sha256='1'*64, virtual_size=85899345920)))
'@ | Set-Content -LiteralPath (Join-Path $temp 'prepare_import.py') -Encoding UTF8
    @'
import sys, json, os
from pathlib import Path
assert not os.environ.get('JFROG_ACCESS_TOKEN')
assert '--non-interactive' in sys.argv
opts = dict(arg[2:].split('=',1) for arg in sys.argv if arg.startswith('--') and '=' in arg)
if opts['source'] == 'import':
    assert not any('iso=' in arg for arg in sys.argv[1:])
if sys.argv[1] == 'deploy':
    rows = json.loads(Path(opts['host-checks']).read_text(encoding='utf-8'))
    assert rows and all(r['status'] in ('PASS','WARN') for r in rows)
    assert any(r['check']=='Media preparation' for r in rows)
    assert 'offline-test-token' not in json.dumps(rows)
    Path(__file__).with_name('handoff').touch()
    if 'report-path' in opts:
        with open(opts['report-path'], 'x', encoding='utf-8') as stream:
            json.dump(dict(checks=rows, exitCode=0), stream)
else:
    assert 'host-checks' not in opts and 'report-path' not in opts
print(json.dumps(opts))
'@ | Set-Content -LiteralPath (Join-Path $temp 'deploy.py') -Encoding UTF8
    $arguments = (& $wrapper @parameters -Operation Plan) | ConvertFrom-Json
    Assert-Check ($mock.Calls -eq 2 -and $arguments.source -eq 'import') 'pinned OVA reuses cache'
    Assert-Check ($arguments.firmware -eq 'uefi' -and $arguments.'disk-bus' -eq 'virtio') 'OVA profile hardware'
    Assert-Check ($arguments.'disk-image' -eq (Join-Path $storage 'import disk.qcow2') -and
                  $arguments.'disk-sha256' -eq ('1' * 64)) 'converted disk path and digest'
    $proof = Join-Path $temp 'host success.json'
    $handoff = Join-Path $temp 'handoff'
    $arguments = (& $wrapper @parameters -Operation Deploy -ImportProfile ws02-ovf -ReportPath $proof) | ConvertFrom-Json
    Assert-Check ($mock.Calls -eq 8 -and $arguments.firmware -eq 'bios' -and
                  $arguments.'disk-bus' -eq 'sata') 'OVF descriptor, sibling VMDK and profile override'
    Assert-Check ([IO.File]::Exists($handoff) -and ![IO.File]::Exists($arguments.'host-checks')) 'Temporary host results lifecycle'
    $record = Get-Content -LiteralPath $proof -Raw | ConvertFrom-Json
    Assert-Check ($record.checks.check -contains 'ws02-ovf VMDK' -and $record.checks.check -notcontains 'ws01-ova export') 'Check only selected profile'
    $env:DEPLOYMENT_SOURCE = $null
    $env:IMPORT_PROFILE = $null
    # Prove deployment cannot hand off to Python when any required host check fails.
    [IO.File]::Delete($handoff)
    $saved = [IO.File]::ReadAllText($proof)
    Assert-Rejected { & $wrapper @parameters -Source iso -Operation Deploy -ReportPath $proof } 'new report filename'
    Assert-Check ([IO.File]::ReadAllText($proof) -eq $saved) 'Never overwrite an earlier validation report'
    $mock.Status = 403
    $denied = Join-Path $temp 'denied.json'
    Assert-Rejected { & $wrapper @parameters @pins -Source iso -Operation Deploy -ReportPath $denied } 'preflight failed'
    $raw = [IO.File]::ReadAllText($denied)
    $result = $raw | ConvertFrom-Json
    Assert-Check ($result.failed -ge 1 -and $result.exitCode -eq 1 -and $result.checks.message -match 'HTTP 403' -and
                  !$raw.Contains($mock.Credential)) 'JFrog failure blocks even pinned cache hits and writes a safe report'
    $mock.Status = 200
    $mock.Free = 1GB
    $low = Join-Path $temp 'space.json'
    Assert-Rejected { & $wrapper @parameters -Source import -ImportProfile ws01-ova -Operation Deploy -ReportPath $low } 'preflight failed'
    $result = Get-Content -LiteralPath $low -Raw | ConvertFrom-Json
    Assert-Check ($result.exitCode -eq 1 -and $result.checks.check -contains 'Cache space') 'Insufficient space blocks OVA staging'
    $mock.Free = 128GB
    $bad = Join-Path $temp 'bad-profile.json'
    Assert-Rejected { & $wrapper @parameters -Source import -ImportProfile unknown -Operation Deploy -ReportPath $bad } 'Unknown import profile'
    $result = Get-Content -LiteralPath $bad -Raw | ConvertFrom-Json
    Assert-Check ($result.failed -ge 1 -and $result.exitCode -eq 1 -and ![IO.File]::Exists($handoff)) 'No handoff after early profile or validation errors'
    # Pinned repository overrides and local files follow the same gate without requiring a JSON config.
    $custom = @{
        WindowsArtifact=$example.WindowsArtifact; VirtioArtifact=$example.VirtioArtifact
        ArtifactoryUrl=$example.ArtifactoryUrl; CacheDirectory=$storage; NonInteractive=$true
    }
    $arguments = (& $wrapper @custom @pins -Source iso -Operation Deploy) | ConvertFrom-Json
    Assert-Check ($arguments.'windows-iso' -and $arguments.'virtio-iso' -and
                  ![IO.File]::Exists($arguments.'host-checks')) 'ISO flags and check result cleanup'
    $callsAfterDeploy = $mock.Calls
    $local = @{WindowsIso=$arguments.'windows-iso'; VirtioIso=$arguments.'virtio-iso'}
    $arguments = (& $wrapper @local -CacheDirectory $storage -NonInteractive -Source iso -Operation Deploy) | ConvertFrom-Json
    Assert-Check ($mock.Calls -eq $callsAfterDeploy -and $arguments.source -eq 'iso') 'Local ISO selection skips JFrog'
    $mock.SourcePrompts = 0
    $mock.ProfilePrompts = 0
    $mock.SourceChoice = '2'
    & $wrapper -ConfigPath $config -Operation Fetch
    $mock.SourceChoice = '1'
    & $wrapper -ConfigPath $config -Operation Fetch @pins
    Assert-Check ($mock.SourcePrompts -eq 2 -and $mock.ProfilePrompts -eq 1) 'one source prompt and profile for import only'
    $mock.SourceChoice = 'wrong'
    Assert-Rejected { & $wrapper -ConfigPath $config -Operation Fetch } 'Choose iso or import'
    $example.ImportProfiles.PSObject.Properties.Remove('ws01-ova')
    $ovf.DiskSha256 = $mock.Digests['vm-exports-local/ws02/v1/Disk%201.vmdk']
    $ovf.Sha256 = $mock.Digests[$ovf.Artifact]
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    & $wrapper @parameters -Operation Fetch -Source import
    Assert-Check ($mock.Calls -eq $callsAfterDeploy) 'single profile and both pinned files rechecked without HTTP'
    $ovf.DiskSha256 = '0' * 64
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    Assert-Rejected { & $wrapper @parameters -Source import -Operation Fetch } 'SHA-256 mismatch'
    foreach ($badName in @('../escape.vmdk', 'AUX.vmdk', 'source.ovf', 'server:volume.vmdk')) {
        ('print(''["' + $badName + '"]'')') | Set-Content -LiteralPath (Join-Path $temp 'prepare_import.py') -Encoding UTF8
        Assert-Rejected { & $wrapper @parameters -Source import -Operation Fetch } 'safe sibling VMDK'
    }
    $ovf.BootDriverReady = 'false'
    $example | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $config -Encoding UTF8
    Assert-Rejected { & $wrapper @parameters -Source import -Operation Plan } 'Unexpected import setting'
    Assert-Check ($env:JFROG_ACCESS_TOKEN -eq 'offline-test-token') 'restore caller environment after import'
    Write-Host 'Jump server checks passed.'
} finally {
    $env:JFROG_ACCESS_TOKEN = $beforeToken
    $env:ISO_ROOT = $priorRoot
    $env:DEPLOYMENT_SOURCE = $priorSource
    $env:IMPORT_PROFILE = $priorProfile
    [IO.Directory]::Delete($temp, $true)
}
