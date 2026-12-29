#Requires -Version 5.1
# Run in a fresh PowerShell session. All HTTP responses and credentials are synthetic.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$source = [IO.File]::ReadAllText((Join-Path $project 'scripts/Publish-WindowsTransfer.ps1'))
$ctor = '[System.Net.Http.HttpClientHandler]::new()'
if ([regex]::Matches($source, [regex]::Escape($ctor)).Count -ne 1) {
    throw 'Cannot isolate the HTTP handler. Refusing to invoke the publisher.'
}
$mocked = $source.Replace($ctor, '[MockTransferHandler]::new()')
if ($mocked -match 'HttpClientHandler|Invoke-WebRequest|Invoke-RestMethod|WebClient|WebRequest|curl\b' -or
    [regex]::Matches($mocked, '\[System\.Net\.Http\.HttpClient\]::new\(').Count -ne 1 -or
    $mocked -notmatch '\$handler\s*=\s*\[MockTransferHandler\]::new\(\)' -or
    $mocked -notmatch '\[System\.Net\.Http\.HttpClient\]::new\(\s*\$handler\s*[,)]') {
    throw 'Unexpected HTTP implementation. Refusing to invoke the publisher.'
}

Add-Type -AssemblyName System.Net.Http
Add-Type -AssemblyName System.IO.Compression
$compile = @{}
if ($PSVersionTable.PSEdition -eq 'Desktop') { $compile.ReferencedAssemblies = @('System.dll','System.Net.Http.dll') }
Add-Type @compile -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Threading;
using System.Threading.Tasks;

public sealed class MockTransferHandler : HttpMessageHandler {
    public bool AllowAutoRedirect = true, UseCookies = true;
    public static string Prefix, Name, Auth, Mode;
    public static List<string> Calls = new List<string>();
    public static Dictionary<string, byte[]> Store = new Dictionary<string, byte[]>();
    static HttpResponseMessage Reply(int status, byte[] bytes = null) {
        return new HttpResponseMessage((HttpStatusCode)status) {
            Content = new ByteArrayContent(bytes ?? new byte[0])
        };
    }
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage req, CancellationToken ct) {
        string url = req.RequestUri.AbsoluteUri;
        string key = url.StartsWith(Prefix, StringComparison.Ordinal) ? url.Substring(Prefix.Length) : "";
        Calls.Add(req.Method.Method + " " + key);
        if (AllowAutoRedirect || UseCookies || req.Headers.Authorization == null ||
            req.Headers.Authorization.ToString() != Auth || (key != Name && key != "SHA256SUMS.txt"))
            throw new Exception("Unsafe HTTP request or unexpected credentials, target or name.");
        if (req.Method == HttpMethod.Get) {
            int status;
            if (Int32.TryParse(Mode, out status)) return Reply(status);
            if (Mode == "network") throw new HttpRequestException("Offline simulation");
            if (!Store.ContainsKey(key)) return Reply(404);
            if (Mode == "corrupt" || (Mode == "badzip" && key == Name)) return Reply(200, new byte[] { 42 });
            return Reply(200, Store[key]);
        }
        if (req.Method != HttpMethod.Put || Store.ContainsKey(key)) return Reply(409);
        if (req.Headers.IfNoneMatch.ToString() != "*") return Reply(412);
        byte[] body = await req.Content.ReadAsByteArrayAsync();
        using (var sha = SHA256.Create()) {
            string hex = BitConverter.ToString(sha.ComputeHash(body)).Replace("-", "");
            string header = String.Join("", req.Headers.GetValues("X-Checksum-Sha256"));
            if (!hex.Equals(header, StringComparison.OrdinalIgnoreCase)) return Reply(400);
        }
        if (Mode == "deny") return Reply(403);
        Store.Add(key, body);
        return Reply(201);
    }
}
'@

function Assert-Case([bool]$Ok, [string]$Message) {
    if (!$Ok) { throw "Transfer test failed. $Message" }
}

function Invoke-Case([string]$Label, [hashtable]$Options, [int]$Expected = 0, [string]$Mode = '') {
    $dest = Join-Path $temp ([guid]::NewGuid().ToString('N'))
    [MockTransferHandler]::Mode = $Mode
    [MockTransferHandler]::Calls.Clear()
    $capture = [IO.StringWriter]::new()
    $saved = [Console]::Error
    $messages = ''
    try {
        [Console]::SetError($capture)
        $messages = (& $runner @Options -Destination $dest -NonInteractive *>&1 | Out-String)
        $status = $LASTEXITCODE
    } finally {
        [Console]::SetError($saved)
        $messages += $capture.ToString()
        $capture.Dispose()
    }
    Assert-Case (!$messages.Contains($dummy) -and !$messages.Contains($encoded)) "$Label leaked authentication data"
    Assert-Case ($status -eq $Expected) "$Label exited $status. $messages"
    if ($Expected -eq 0) {
        Assert-Case ([IO.File]::Exists((Join-Path $dest 'rke2-windows/MANIFEST.sha256'))) "$Label extraction"
    }
    return [MockTransferHandler]::Calls -join '|'
}

$temp = Join-Path ([IO.Path]::GetTempPath()) ('publish tests ' + [guid]::NewGuid().ToString('N'))
$runner = Join-Path $temp 'MockedPublisher.ps1'
$original = $env:JFROG_ACCESS_TOKEN
try {
    $env:JFROG_ACCESS_TOKEN = $null
    $null = [IO.Directory]::CreateDirectory($temp)
    [IO.File]::WriteAllText($runner, $mocked, [Text.Encoding]::UTF8)
    $dummy = [guid]::NewGuid().ToString('N')
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("x:$dummy"))
    $url = 'https://jfrog.example.invalid/artifactory'
    $remote = @{ ArtifactoryUrl = $url; Repository = 'generic-local'; Folder = 'team/releases'
                 AccessToken = (ConvertTo-SecureString -AsPlainText -Force -String $dummy) }
    foreach ($suffix in @('', '-briefing')) {
        $name = "rke2-windows-transfer$suffix.zip"
        $zip = Join-Path $project "dist/$name"
        if (![IO.File]::Exists($zip)) {
            if ($suffix -and !(Test-Path -LiteralPath (Join-Path $project 'output/windows-server-rke2-executive.pptx'))) {
                Write-Warning 'No briefing assets. Skipping optional briefing tests.'
                continue
            }
            $zip = Join-Path $temp $name
            $python = if (Get-Command python3 -ErrorAction SilentlyContinue) { 'python3' } else { 'python' }
            # Avoid embedded double quotes when Windows PowerShell passes -c to Python.
            $build = "import runpy,sys,pathlib; p=runpy.run_path(sys.argv[1]); out=pathlib.Path(sys.argv[2]); out.write_bytes(p['make_zip'](p['collect'](p['ROOT'],'briefing' in out.name)))"
            & $python -I -B -c $build (Join-Path $project 'scripts/package_transfer.py') $zip
            if ($LASTEXITCODE) { throw 'Could not build offline fixture.' }
        }
        $hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLowerInvariant()
        $local = @{ PackagePath = $zip; ExpectedSha256 = $hash }
        $send = $local + $remote
        $receive = $remote + @{ Receive = $true; ExpectedSha256 = $hash; Briefing = [bool]$suffix }
        [MockTransferHandler]::Prefix = "$url/generic-local/team/releases/$hash/"
        [MockTransferHandler]::Name = $name
        [MockTransferHandler]::Auth = "Bearer $dummy"
        [MockTransferHandler]::Store.Clear()
        $store = [MockTransferHandler]::Store

        Assert-Case (!(Invoke-Case 'local check' ($local + @{ VerifyOnly = $true }))) 'Verification contacted JFrog'
        $calls = Invoke-Case 'first publish' $send
        Assert-Case ($calls.StartsWith("GET $name|GET SHA256SUMS.txt|")) 'Expected both prechecks before writing'
        foreach ($file in $name, 'SHA256SUMS.txt') {
            $ops = ($calls.Split('|') | Where-Object { $_.EndsWith(" $file") }) -join '|'
            Assert-Case ($ops -eq "GET $file|PUT $file|GET $file") "Precheck and readback for $file"
        }
        Assert-Case ([Convert]::ToBase64String($store[$name]) -ceq [Convert]::ToBase64String([IO.File]::ReadAllBytes($zip))) 'ZIP bytes changed'
        Assert-Case ([Text.Encoding]::ASCII.GetString($store['SHA256SUMS.txt']).Trim() -ceq "$hash  $name") 'Incorrect checksum file'
        Assert-Case ((Invoke-Case 'repeat publish' $send) -notmatch 'PUT') 'Replaced an existing release'
        [MockTransferHandler]::Auth = "Basic $encoded"
        Assert-Case ((Invoke-Case 'jump server' ($receive + @{AuthMode='Basic'; Username='x'})) -notmatch 'PUT') 'Receive uploaded data'
        if ($suffix) { continue }
        [MockTransferHandler]::Auth = "Bearer $dummy"
        Assert-Case ((Invoke-Case 'bad checksum download' $receive 1 'corrupt') -eq 'GET SHA256SUMS.txt') 'Receive trusted an incorrect checksum'
        Assert-Case ((Invoke-Case 'bad ZIP download' $receive 1 'badzip') -eq "GET SHA256SUMS.txt|GET $name") 'Expected ZIP check after checksum check'
        foreach ($fault in 'corrupt','network','302','401','403','500') {
            $calls = Invoke-Case "GET $fault" $send 1 $fault
            Assert-Case ($calls.StartsWith('GET ') -and $calls -notmatch 'PUT') "Wrote after GET $fault"
        }
        $store.Clear()
        Assert-Case ((Invoke-Case 'PUT denied' $send 1 'deny') -match 'PUT') 'No PUT attempted'
        $calls = Invoke-Case 'bad readback' $send 1 'corrupt'
        Assert-Case ($calls -match 'PUT .*GET ' -and $store.Count -eq 1) 'Bad readback did not stop publication'
        $calls = Invoke-Case 'resume after failed readback' $send
        Assert-Case ($calls -notmatch 'PUT .*\.zip' -and $calls.EndsWith('PUT SHA256SUMS.txt|GET SHA256SUMS.txt')) 'Expected checksum-only retry'
        $null = $store.Remove($name)
        Assert-Case ((Invoke-Case 'conflicting checksum' $send 1 'corrupt') -notmatch 'PUT') 'Wrote ZIP before validating existing checksum'
        foreach ($changes in @(@{ExpectedSha256 = '0' * 64}, @{Folder = '../other'}, @{ArtifactoryUrl = $url.Replace('https:', 'http:')})) {
            $bad = $send.Clone()
            foreach ($field in $changes.Keys) { $bad[$field] = $changes[$field] }
            Assert-Case (!(Invoke-Case "Rejected $($changes.Keys)" $bad 1)) 'Invalid input contacted JFrog'
        }
        $broken = Join-Path $temp 'changed.zip'
        [IO.File]::Copy($zip, $broken)
        $stream = [IO.File]::Open($broken, [IO.FileMode]::Open)
        $archive = [IO.Compression.ZipArchive]::new($stream, [IO.Compression.ZipArchiveMode]::Update)
        try { $archive.GetEntry('rke2-windows/README.md').Delete() } finally { $archive.Dispose() }
        $bad = $remote + @{PackagePath = $broken; ExpectedSha256 = (Get-FileHash -LiteralPath $broken).Hash}
        Assert-Case (!(Invoke-Case 'missing file' $bad 1)) 'Incomplete ZIP contacted JFrog'
        $tampered = [IO.File]::ReadAllBytes($zip)
        $index = [Text.Encoding]::ASCII.GetString($tampered).IndexOf('  .github/actionlint.yaml', [StringComparison]::Ordinal)
        Assert-Case ($index -ge 64) 'Cannot locate the first hash in the ZIP manifest'
        $tampered[$index - 1] = [byte][char]'X'
        [IO.File]::WriteAllBytes($broken, $tampered)
        $bad.ExpectedSha256 = (Get-FileHash -LiteralPath $broken).Hash
        Assert-Case (!(Invoke-Case 'damaged manifest' $bad 1)) 'Damaged ZIP contacted JFrog'
    }
    Write-Output 'Offline transfer publishing checks passed.'
} finally {
    $env:JFROG_ACCESS_TOKEN = $original
    if ([IO.Directory]::Exists($temp)) { [IO.Directory]::Delete($temp, $true) }
}
