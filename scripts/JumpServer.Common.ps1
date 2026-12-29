#Requires -Version 5.1
# Shared by Deploy-Windows.ps1 and Test-WindowsPreflight.ps1. Dot-source in
# script scope. Callers own the credential lifetime, settings, profiles and HTTP client.
function Get-Setting([string]$Key, [string]$Provided, [string]$Default = '') {
    if ($Provided) { return $Provided }
    if ($settings[$Key]) { return [string]$settings[$Key] }
    return $Default
}

function Get-RequiredValue([string]$Value, [string]$Label) {
    if (!$Value -and !$NonInteractive) { $Value = Read-Host $Label }
    if ([string]::IsNullOrWhiteSpace($Value)) { throw "Missing $Label." }
    return $Value.Trim()
}

function Read-ImportProfiles($Config) {
    if ($Config -isnot [pscustomobject]) { throw 'ImportProfiles must be an object of named profiles.' }
    foreach ($entry in $Config.PSObject.Properties) {
        if ($entry.Name -notmatch '^[a-z0-9][a-z0-9._-]{0,62}$' -or $entry.Value -isnot [pscustomobject]) {
            throw 'Use a simple import profile name and a JSON object of settings.'
        }
        $spec = @{}
        foreach ($field in $entry.Value.PSObject.Properties) {
            if ($field.Name -eq 'BootDriverReady' -and $field.Value -is [bool]) {
                $spec[$field.Name] = $field.Value
            } elseif ($field.Name -in @('Artifact','Sha256','DiskSha256','Firmware','DiskBus') -and $field.Value -is [string]) {
                $spec[$field.Name] = $field.Value.Trim()
            } else {
                throw "Unexpected import setting or value in $($entry.Name). Use the example JSON without credentials."
            }
        }
        $profiles[$entry.Name] = $spec
    }
}

function Read-JumpSettings {
    if ($ConfigPath) {
        $known = @('ArtifactoryUrl','AuthMode','Username','CacheDirectory',
                   'WindowsArtifact','WindowsSha256','VirtioArtifact','VirtioSha256',
                   'KubectlArtifact','KubectlSha256','VirtctlArtifact','VirtctlSha256',
                   'PythonArtifact','PythonSha256','QemuImgExe')
        try { $config = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json }
        catch { throw 'Could not read jump server JSON. Check the file, syntax and permissions.' }
        if ($config -isnot [pscustomobject]) { throw 'The config must be a single JSON object.' }
        foreach ($entry in $config.PSObject.Properties) {
            if ($entry.Name -eq 'ImportProfiles') {
                Read-ImportProfiles $entry.Value
                continue
            }
            if ($entry.Name -notin $known -or $entry.Value -isnot [string]) {
                throw 'Unrecognized config property or non-string value. Use the jump server example. Never store tokens in JSON.'
            }
            $settings[$entry.Name] = $entry.Value.Trim()
        }
    }
}

function Get-LocalPath([string]$Value) {
    return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Value)
}

function Get-ArtifactKey([string]$Value) {
    # Only accept raw, repository-relative names. A URL or traversal cannot change the host.
    if ($Value -match '[\\:?#%\x00-\x1f]' -or $Value -notmatch '^[^/]+/.+') {
        throw 'Use the raw repository key and file path, e.g. generic-local/server/Windows Server.iso.'
    }
    $encoded = foreach ($part in $Value.Split('/')) {
        if (!$part.Trim() -or $part -in @('.', '..')) { throw 'Invalid artifact path segment.' }
        [Uri]::EscapeDataString($part)
    }
    return $encoded -join '/'
}

function Open-ArtifactClient {
    if ($null -ne $script:http) { return }
    try { Initialize-ArtifactClient }
    catch {
        if ($null -ne $script:http) { $script:http.Dispose(); $script:http = $null }
        throw
    }
}

function Initialize-ArtifactClient {
    if ($null -ne $script:http) { return }
    $base = Get-RequiredValue $ArtifactoryUrl 'Artifactory base URL (https://host/artifactory)'
    $uri = [Uri]$base
    if (!$uri.IsAbsoluteUri -or $uri.Scheme -ne 'https' -or !$uri.Host -or $uri.UserInfo -or
        $uri.Query -or $uri.Fragment -or $uri.AbsolutePath -match '/ui(/|$)') {
        throw 'Use the HTTPS Artifactory service URL without credentials, UI paths, queries or fragments.'
    }
    $script:baseUrl = $uri.AbsoluteUri.TrimEnd('/')
    Add-Type -AssemblyName System.Net.Http
    $handler = [System.Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseCookies = $false
    $script:http = [System.Net.Http.HttpClient]::new($handler)
    $script:http.Timeout = [TimeSpan]::FromMinutes(2)
    $script:http.DefaultRequestHeaders.Add('X-JFrog-Download-Redirect-To', 'None')
    if ($AuthMode -eq 'Anonymous') { return }
    if ($AuthMode -eq 'Basic') {
        $user = Get-RequiredValue $Username 'JFrog username'
        if ($user.Contains(':')) { throw 'A Basic authentication username cannot contain a colon.' }
    }
    if (!$script:tokenText -and !$NonInteractive) {
        $secure = Read-Host "JFrog token for $($uri.Authority)" -AsSecureString
        $script:tokenText = [Net.NetworkCredential]::new('', $secure).Password
    }
    if ([string]::IsNullOrWhiteSpace($script:tokenText)) {
        throw 'Provide JFROG_ACCESS_TOKEN, a secure -AccessToken, or use approved anonymous access.'
    }
    $value = $script:tokenText
    if ($AuthMode -eq 'Basic') {
        $value = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($user + ':' + $value))
    }
    try {
        $script:http.DefaultRequestHeaders.Authorization =
            [System.Net.Http.Headers.AuthenticationHeaderValue]::new($AuthMode, $value)
    } catch { throw 'Invalid authorization value. Check the token format.' }
}

function Request-Artifact([string]$Key, [switch]$Metadata) {
    Open-ArtifactClient
    $prefix = if ($Metadata) { '/api/storage/' } else { '/' }
    try {
        $response = $script:http.GetAsync($script:baseUrl + $prefix + $Key,
            [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
    } catch {
        throw 'Artifactory connection failed. Check DNS, trusted TLS certificates, proxy and network access.'
    }
    $status = [int]$response.StatusCode
    if ($status -ne 200) {
        $response.Dispose()
        if ($status -ge 300 -and $status -lt 400) {
            throw 'Artifactory redirected the request. Use a direct service URL that streams the file.'
        }
        $part = if ($Metadata) { 'metadata' } else { 'file' }
        throw "Artifactory $part request returned HTTP $status. Check the repository path and read permissions."
    }
    return $response
}

function Get-RepositoryHash([string]$Key) {
    $response = Request-Artifact -Key $Key -Metadata
    try {
        $load = $response.Content.LoadIntoBufferAsync(1048576)
        if (!$load.Wait(60000)) { throw 'Metadata read timeout.' }
        $data = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        $sha = [string]$data.checksums.sha256
        if ($sha -notmatch '^[a-fA-F0-9]{64}$') { throw 'Missing checksum.' }
        return $sha
    } catch {
        throw 'Artifactory did not return valid SHA-256 metadata. Supply an approved SHA-256 or check /api/storage access.'
    } finally { $response.Dispose() }
}

function Save-ArtifactStream([string]$Key, [string]$Destination) {
    $response = Request-Artifact -Key $Key
    try {
        $stream = $response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
        $output = [IO.File]::Open($Destination, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try {
            $buffer = [byte[]]::new(1048576)
            [long]$nextReport = 512MB
            while ($true) {
                $task = $stream.ReadAsync($buffer, 0, $buffer.Length)
                if (!$task.Wait(120000)) { throw 'Artifactory transfer stalled for two minutes.' }
                $count = $task.GetAwaiter().GetResult()
                if ($count -eq 0) { break }
                $output.Write($buffer, 0, $count)
                if ($output.Length -ge $nextReport) {
                    [Console]::Error.WriteLine(('  {0:N0} MiB downloaded' -f ($output.Length / 1MB)))
                    $nextReport += 512MB
                }
            }
            $length = $response.Content.Headers.ContentLength
            if ($null -ne $length -and $output.Length -ne $length) { throw 'Incomplete Artifactory transfer.' }
        } finally { $output.Dispose() }
    } finally { $response.Dispose() }
}

function Assert-FileHash([string]$File, [string]$Expected) {
    if ($Expected -notmatch '^[a-fA-F0-9]{64}$') { throw 'Expected a 64-character SHA-256 digest.' }
    if ((Get-FileHash -LiteralPath $File -Algorithm SHA256).Hash -ne $Expected) {
        throw "SHA-256 mismatch for $([IO.Path]::GetFileName($File)). Inspect the artifact or cached copy before retrying."
    }
}

function Get-CachedFile([string]$Artifact, [string]$Hash, [string]$Filename) {
    $key = Get-ArtifactKey $Artifact
    if (!$Hash -and $Filename -match '\.(iso|ova|ovf|vmdk)$') { $Hash = Get-RepositoryHash $key }
    if ($Hash -notmatch '^[a-fA-F0-9]{64}$') {
        throw "Configure an approved SHA-256 digest for $Filename before downloading it."
    }
    $dir = Join-Path $CacheDirectory $Hash.ToLowerInvariant()
    $file = Join-Path $dir $Filename
    if (Test-Path -LiteralPath $file -PathType Leaf) {
        Assert-FileHash $file $Hash
        [Console]::Error.WriteLine("Verified cached $file")
        return $file
    }
    $null = [IO.Directory]::CreateDirectory($dir)
    $partial = $file + '.' + [Guid]::NewGuid().ToString('N') + '.partial'
    [Console]::Error.WriteLine("Downloading $Filename from Artifactory...")
    try {
        Save-ArtifactStream $key $partial
        Assert-FileHash $partial $Hash
        try { [IO.File]::Move($partial, $file) }
        catch [IO.IOException] {
            if (![IO.File]::Exists($file)) { throw }
            Assert-FileHash $file $Hash
        }
    } finally {
        if ([IO.File]::Exists($partial)) { [IO.File]::Delete($partial) }
    }
    [Console]::Error.WriteLine("Verified $file")
    return $file
}

function Find-Python {
    if ($PythonExe) {
        $file = Get-LocalPath $PythonExe
        if (![IO.File]::Exists($file)) { throw "Python executable not found at $file" }
        return $file
    }
    foreach ($program in @('python.exe','python3.exe','python3','python')) {
        $app = Get-Command $program -CommandType Application -ErrorAction SilentlyContinue |
            Where-Object { $_.Source -notmatch '\\Microsoft\\WindowsApps\\' } | Select-Object -First 1
        if ($app) { return $app.Source }
    }
    throw 'Install Python 3.9+ or configure PythonArtifact and PythonSha256 in the jump server JSON.'
}

function Find-QemuImg {
    $file = $settings['QemuImgExe']
    if (!$file) {
        $app = Get-Command 'qemu-img' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($app) { $file = $app.Source }
    }
    if (!$file -or ![IO.Path]::IsPathRooted($file) -or ![IO.File]::Exists($file) -or
        ([IO.Path]::DirectorySeparatorChar -eq '\' -and $file -notmatch '^(?:[A-Za-z]:[\\/]|\\\\).+\.exe$')) {
        throw 'Install qemu-img on PATH or configure QemuImgExe with the absolute path to qemu-img.exe.'
    }
    return $file
}

function Add-Result([string]$Scope, [string]$Check, [ValidateSet('PASS','WARN','FAIL')][string]$Status, [string]$Message) {
    # Keep log entries on one line, including names received from a remote system.
    $entry = [ordered]@{scope=$Scope; check=$Check; status=$Status; message=$Message}
    foreach ($field in 'scope','check','message') {
        $value = $entry[$field] -replace '[\x00-\x1f\x7f]', ' '
        if ($script:tokenText) { $value = $value.Replace($script:tokenText, '[redacted]') }
        $entry[$field] = $value
    }
    $results.Add([pscustomobject]$entry)
    $color = @{ PASS='Green'; WARN='Yellow'; FAIL='Red' }[$Status]
    Write-Host ("[{0}] {1} / {2} - {3}" -f $Status,$entry.scope,$entry.check,$entry.message) -ForegroundColor $color
}

function New-PreflightSummary([string]$Remaining, [bool]$FullMedia, [bool]$StrictWarnings = $false) {
    $failed = @($results | Where-Object { $_.status -eq 'FAIL' }).Count
    $warnings = @($results | Where-Object { $_.status -eq 'WARN' }).Count
    $passed = $results.Count - $failed - $warnings
    $code = if ($failed) { 1 } elseif ($StrictWarnings -and $warnings) { 2 } else { 0 }
    return [ordered]@{
        checkedAtUtc=[DateTime]::UtcNow.ToString('o'); source=$Source; verifyMedia=[bool]$FullMedia
        passed=$passed; warnings=$warnings; failed=$failed; exitCode=$code; checks=$results.ToArray(); remaining=$Remaining
    }
}

function Save-PreflightReport($Report, [string]$ReportPath) {
    $path = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ReportPath)
    $bytes = [Text.Encoding]::UTF8.GetBytes(($report | ConvertTo-Json -Depth 6))
    $outFile = [IO.File]::Open($path, 'CreateNew', 'Write', 'None')
    try { $outFile.Write($bytes,0,$bytes.Length) } finally { $outFile.Dispose() }
}
