#Requires -Version 5.1
<#
.SYNOPSIS
Verify and extract an approved Windows transfer ZIP, then publish it to JFrog.
.DESCRIPTION
Run this independently reviewed file outside the ZIP. An approved digest from a
separate trusted source is always required. No archived code is executed.
Use -VerifyOnly for offline extraction. Use -Receive on the jump server with
a read-only identity. The repository stores the unchanged ZIP and SHA256SUMS.txt
under Folder/<ZIP SHA-256>/. Interactive use prompts before any network contact.
.EXAMPLE
.\Publish-WindowsTransfer.ps1 -PackagePath .\rke2-windows-transfer.zip -VerifyOnly
.EXAMPLE
.\Publish-WindowsTransfer.ps1 -PackagePath .\rke2-windows-transfer.zip -ArtifactoryUrl https://jfrog.example.invalid/artifactory -Repository generic-local
.EXAMPLE
.\Publish-WindowsTransfer.ps1 -Receive -ArtifactoryUrl https://jfrog.example.invalid/artifactory -Repository generic-local
#>
[CmdletBinding()]
param(
    [string]$PackagePath,
    [string]$ExpectedSha256,
    [string]$Destination,
    [switch]$VerifyOnly,
    [switch]$Receive,
    [switch]$Briefing,
    [string]$ArtifactoryUrl,
    [string]$Repository,
    [string]$Folder = 'kubevirt/windows',
    [ValidateSet('Bearer','Basic')][string]$AuthMode = 'Bearer',
    [string]$Username,
    [SecureString]$AccessToken,
    [switch]$NonInteractive
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$maxArchive = 8MB

function Read-TransferValue([string]$Value, [string]$Prompt) {
    if ([string]::IsNullOrWhiteSpace($Value) -and !$NonInteractive) { $Value = Read-Host $Prompt }
    if ([string]::IsNullOrWhiteSpace($Value)) { throw "Required input missing. $Prompt" }
    return $Value.Trim()
}

function Get-TransferHash([byte[]]$Bytes) {
    $hasher = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($hasher.ComputeHash($Bytes)).Replace('-','').ToLowerInvariant() }
    finally { $hasher.Dispose() }
}

function Get-LocalTransferPath([string]$Value) {
    if ($PWD.Provider.Name -ne 'FileSystem' -or $Value -match '^[\\/]{2}|::') {
        throw 'Use a local filesystem path.'
    }
    $full = [IO.Path]::GetFullPath([IO.Path]::Combine($PWD.ProviderPath, $Value))
    if ($full -match '^[\\/]{2}' -or $full.Substring([IO.Path]::GetPathRoot($full).Length).Contains(':')) {
        throw 'Network paths and alternate streams are unsupported.'
    }
    if ([IO.Path]::DirectorySeparatorChar -eq '\' -and
        [IO.DriveInfo]::new([IO.Path]::GetPathRoot($full)).DriveType -eq [IO.DriveType]::Network) {
        throw 'Use a local drive for staging.'
    }
    return $full
}

function Read-TransferZip([string]$Path) {
    $inputFile = [IO.FileInfo]::new($Path)
    if (!$inputFile.Exists -or $inputFile.Extension -ine '.zip' -or
        ($inputFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Select a local ZIP file, not a link or folder.'
    }
    # Read once into bounded memory. Extraction and PUT use these exact bytes.
    $stream = $inputFile.OpenRead()
    try {
        if ($stream.Length -lt 1 -or $stream.Length -gt $maxArchive) { throw 'Expected a transfer ZIP of at most 8 MiB.' }
        $bytes = [byte[]]::new([int]$stream.Length)
        $offset = 0
        while ($offset -lt $bytes.Length) {
            $n = $stream.Read($bytes,$offset,$bytes.Length - $offset)
            if (!$n) { throw 'Incomplete ZIP read.' }
            $offset += $n
        }
        return ,$bytes
    } finally { $stream.Dispose() }
}

function Get-TransferEndpoint([string]$Base, [string]$Repo, [string]$Subfolder, [string]$Digest) {
    # Restrict the raw path before URI canonicalization. No userinfo, query, fragments or matrix parameters.
    if ($Base -notmatch '\Ahttps://[a-zA-Z0-9.-]+(:[0-9]{1,5})?(/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*)*/?\z' -or
        $Base -match '/ui(/|$)' -or ![Uri]::IsWellFormedUriString($Base, [UriKind]::Absolute)) {
        throw 'Use the HTTPS Artifactory service base URL with no UI path, credentials or query.'
    }
    $service = [Uri]$Base
    if (!$service.Host -or $service.Port -le 0 -or $service.UserInfo -or $service.Scheme -ne 'https') {
        throw 'Invalid HTTPS service address.'
    }
    if ($Repo -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\z' -or $Repo -in @('api','ui')) {
        throw 'Enter one local generic repository key.'
    }
    if (!$Subfolder -or $Subfolder.Length -gt 512) { throw 'Invalid repository folder.' }
    $segments = foreach ($part in $Subfolder.Split('/')) {
        if ($part -cnotmatch '\A[A-Za-z0-9_-][A-Za-z0-9 ._-]{0,127}\z' -or $part -match '[. ]$') {
            throw 'Use slash-separated folder names with letters, digits, spaces, dots, dashes or underscores.'
        }
        [Uri]::EscapeDataString($part)
    }
    return $service.AbsoluteUri.TrimEnd('/') + '/' + $Repo + '/' + ($segments -join '/') + '/' + $Digest
}

function New-TransferClient([SecureString]$Token, [string]$Mode, [string]$User) {
    Add-Type -AssemblyName System.Net.Http
    $handler = [System.Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseCookies = $false
    $connection = [System.Net.Http.HttpClient]::new($handler)
    try {
        $connection.Timeout = [TimeSpan]::FromMinutes(2)
        $connection.MaxResponseContentBufferSize = $maxArchive
        $connection.DefaultRequestHeaders.Add('X-JFrog-Download-Redirect-To', 'None')
        $value = [Net.NetworkCredential]::new('', $Token).Password
        if ([string]::IsNullOrWhiteSpace($value) -or $value -match '[\s\x00-\x1f\x7f]') { throw 'Invalid token.' }
        if ($Mode -eq 'Basic') {
            $value = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($User + ':' + $value))
        }
        $connection.DefaultRequestHeaders.Authorization =
            [System.Net.Http.Headers.AuthenticationHeaderValue]::new($Mode, $value)
        return $connection
    } catch {
        $connection.Dispose()
        throw 'Could not initialize JFrog authentication. Check the authentication mode and token.'
    } finally { $value = $null }
}

function Invoke-TransferRequest {
    param([string]$Method, [string]$Name, [byte[]]$Body, [switch]$AllowMissing)
    $request = [System.Net.Http.HttpRequestMessage]::new(
        [System.Net.Http.HttpMethod]::new($Method), [Uri]($endpoint + '/' + $Name))
    $response = $null
    try {
        if ($Method -eq 'PUT') {
            $request.Content = [System.Net.Http.ByteArrayContent]::new($Body)
            $request.Content.Headers.ContentType = [System.Net.Http.Headers.MediaTypeHeaderValue]::new('application/octet-stream')
            $request.Headers.Add('X-Checksum-Sha256', (Get-TransferHash -Bytes $Body))
            $request.Headers.Add('If-None-Match', '*')
        }
        try { $response = $client.SendAsync($request).GetAwaiter().GetResult() }
        catch { throw "$Method $Name failed. Check HTTPS trust, connectivity, the 2-minute timeout and the 8 MiB response limit." }
        $status = [int]$response.StatusCode
        if ($AllowMissing -and $Method -eq 'GET' -and $status -eq 404) { return $null }
        if ($Method -eq 'GET' -and $status -eq 200) {
            try { return ,($response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()) }
            catch { throw "Unable to read $Name from Artifactory." }
        }
        if ($Method -eq 'PUT' -and $status -eq 201) { return }
        # The server body and headers can contain sensitive data. Do not print them.
        throw "JFrog returned HTTP $status for $Method $Name. Check the target, permissions and repository policy."
    } finally {
        if ($null -ne $response) { $response.Dispose() }
        $request.Dispose()
    }
}

function Publish-TransferPair([string]$Name, [byte[]]$ZipData, [byte[]]$SumData) {
    $items = [ordered]@{ $Name = $ZipData; 'SHA256SUMS.txt' = $SumData }
    $missing = @()
    # Inspect both objects before the first write. Retry only missing objects.
    foreach ($file in $items.Keys) {
        $current = Invoke-TransferRequest -Method GET -Name $file -AllowMissing
        if ($null -eq $current) { $missing += $file }
        elseif ((Get-TransferHash $current) -ne (Get-TransferHash $items[$file])) {
            throw "Existing $file differs. Refusing to replace it."
        } else { Write-Host "Verified existing $file." }
    }
    foreach ($file in $missing) {
        Invoke-TransferRequest -Method PUT -Name $file -Body $items[$file]
        $copy = Invoke-TransferRequest -Method GET -Name $file
        if ((Get-TransferHash $copy) -ne (Get-TransferHash $items[$file])) {
            throw "Read-back verification failed for $file. Do not release this upload."
        }
        Write-Host "Uploaded and verified $file."
    }
}


function Expand-CheckedTransfer([byte[]]$Bytes, [string]$Destination, [Nullable[bool]]$RequestedBriefing = $null) {
    # Only the two reviewed package_transfer.py layouts are supported. No code from the ZIP runs.
    $required = @'
.gitignore .github/actionlint.yaml
.github/workflows/deploy-windows-jump.yml .github/workflows/deploy-windows.yml
.github/workflows/package-transfer.yml
README.md QUICKSTART.md AUTOMATION.md IMPORT.md WINDOWS-JUMP.md TRANSFER.md
examples/jump-server.example.json
manifests/volumes.yaml manifests/vm-install.yaml manifests/vm-installed.yaml
manifests/vm-import.yaml manifests/import-network-patch.yaml
scripts/Deploy-Windows.ps1 scripts/JumpServer.Common.ps1 scripts/Preflight-Media.ps1
scripts/Test-WindowsPreflight.ps1 scripts/deploy.py scripts/preflight_cluster.py
scripts/prepare_import.py scripts/fetch-tools.sh
scripts/package_transfer.py scripts/Test-Transfer.ps1
tests/test_lifecycle.py tests/test_preflight_cluster.py tests/test_deploy.py
tests/test_prepare_import.py tests/test_workflow_gate.py tests/test_package_transfer.py
tests/Test-Preflight.ps1 tests/Test-JumpServer.ps1 tests/Test-Transfer.ps1
SOURCE.txt MANIFEST.sha256
'@ -split '\s+'
    $optional = @'
diagrams/windows-server-rke2.png diagrams/windows-server-rke2.svg
diagrams/windows-server-rke2-topology.png diagrams/windows-server-rke2-topology.svg
output/pdf/windows-server-rke2.pdf output/pdf/windows-server-rke2-topology.pdf
output/windows-server-rke2-executive.pptx
'@ -split '\s+'

    # Bound the central directory before ZipArchive materializes its entries.
    $end = $Bytes.Length - 22
    if ($end -lt 0 -or $Bytes.Length -gt 8MB -or [BitConverter]::ToUInt32($Bytes, $end) -ne 0x06054b50 -or
        [BitConverter]::ToUInt32($Bytes, $end + 12) -gt 16KB -or
        [BitConverter]::ToUInt16($Bytes, $end + 20) -ne 0) { throw 'Unsupported transfer ZIP.' }
    $count = [BitConverter]::ToUInt16($Bytes, $end + 10)
    $directory = [BitConverter]::ToUInt32($Bytes, $end + 16)
    if ($directory + [BitConverter]::ToUInt32($Bytes, $end + 12) -ne $end -or
        [BitConverter]::ToUInt32($Bytes, $end + 4) -or [BitConverter]::ToUInt16($Bytes, $end + 8) -ne $count) {
        throw 'Invalid transfer ZIP directory.'
    }
    $briefing = $count -eq ($required.Count + $optional.Count)
    if ($null -ne $RequestedBriefing -and $briefing -ne $RequestedBriefing) {
        throw 'The received ZIP has the wrong package variant.'
    }
    if ($briefing) { $required += $optional }
    if ($count -ne $required.Count) { throw 'Unexpected transfer file count.' }
    [Array]::Sort($required, [StringComparer]::Ordinal)
    $files = @{}
    $hashes = [Collections.Generic.Dictionary[string,string]]::new([StringComparer]::Ordinal)
    $manifest = [Text.StringBuilder]::new()
    Add-Type -AssemblyName System.IO.Compression
    $stream = [IO.MemoryStream]::new($Bytes, $false)
    $zip = [IO.Compression.ZipArchive]::new($stream, [IO.Compression.ZipArchiveMode]::Read)
    try {
        if ($zip.Entries.Count -ne $count) { throw 'Inconsistent transfer file count.' }
        $central = $directory
        $local = 0
        for ($i = 0; $i -lt $count; $i++) {
            $entry = $zip.Entries[$i]
            $name = $required[$i]
            $full = 'rke2-windows/' + $name
            # The builder emits only stored, unencrypted regular files with no extra fields.
            # Require both headers to identify the same approved path before forwarding the ZIP.
            if ($central + 46 + $full.Length -gt $end -or $local + 30 + $full.Length -gt $directory -or
                [BitConverter]::ToUInt32($Bytes, $central) -ne 0x02014b50 -or
                [BitConverter]::ToUInt32($Bytes, $central + 8) -or
                [BitConverter]::ToUInt32($Bytes, $central + 28) -ne $full.Length -or
                [BitConverter]::ToUInt32($Bytes, $central + 32) -or
                ([BitConverter]::ToUInt16($Bytes, $central + 38) -band 0x0410) -or
                ([BitConverter]::ToUInt16($Bytes, $central + 40) -band 0xf000) -ne 0x8000 -or
                [BitConverter]::ToUInt32($Bytes, $central + 42) -ne $local -or
                [BitConverter]::ToUInt32($Bytes, $local) -ne 0x04034b50 -or
                [BitConverter]::ToUInt32($Bytes, $local + 6) -or
                [BitConverter]::ToUInt32($Bytes, $local + 18) -ne $entry.Length -or
                [BitConverter]::ToUInt32($Bytes, $local + 22) -ne $entry.Length -or
                [BitConverter]::ToUInt32($Bytes, $local + 26) -ne $full.Length -or
                ![Text.Encoding]::ASCII.GetString($Bytes, $local + 30, $full.Length).Equals($full, [StringComparison]::Ordinal) -or
                !$entry.FullName.Equals($full, [StringComparison]::Ordinal) -or
                $entry.Length -lt 1 -or $entry.Length -gt 1MB -or $entry.CompressedLength -ne $entry.Length) {
                throw 'Unexpected ZIP member, size, order, header or type.'
            }
            $central += 46 + $full.Length
            $local += 30 + $full.Length + $entry.Length
            $reader = [IO.BinaryReader]::new($entry.Open())
            try { $data = $reader.ReadBytes([int]$entry.Length + 1) }
            finally { $reader.Dispose() }
            if ($data.Length -ne $entry.Length) { throw 'Unexpected ZIP data length.' }
            $files[$name] = $data
            $hashes.Add($name, (Get-TransferHash -Bytes $data))
            if ($name -ne 'MANIFEST.sha256') {
                $null = $manifest.Append("$($hashes[$name])  $name`n")
            }
        }
        if ($local -ne $directory -or $central -ne $end) { throw 'Unexpected extra ZIP data.' }
    } finally { $zip.Dispose() }

    if (![Text.Encoding]::ASCII.GetString($files['MANIFEST.sha256']).Equals($manifest.ToString(), [StringComparison]::Ordinal)) {
        throw 'Manifest mismatch. No files extracted.'
    }
    $origin = [Text.Encoding]::ASCII.GetString($files['SOURCE.txt'])
    if ($origin -cnotmatch '\ASource: (local-snapshot|[0-9a-f]{40}|[0-9a-f]{64})\nPackage: (deployment|briefing)\nInstructions: TRANSFER\.md\n\z' -or
        ($Matches[2] -eq 'briefing') -ne $briefing) { throw 'Invalid transfer source or variant.' }
    $revision = $Matches[1]

    # Use trusted names only. Each directory and file must be new in a private local parent.
    $target = [IO.DirectoryInfo]::new($Destination)
    if (!$target.Parent -or !$target.Parent.Exists -or ($target.Parent.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Select an existing local parent folder without links.'
    }
    $null = New-Item -ItemType Directory -Path $target.FullName -ErrorAction Stop
    $base = [IO.Path]::Combine($target.FullName, 'rke2-windows')
    $folders = [Collections.Generic.HashSet[string]]::new([StringComparer]::Ordinal)
    foreach ($name in $required) {
        $path = $base
        foreach ($part in $name.Split('/')) {
            if ($folders.Add($path)) { $null = New-Item -ItemType Directory -Path $path -ErrorAction Stop }
            if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked folder rejected.' }
            $path = [IO.Path]::Combine($path, $part)
        }
        $output = [IO.File]::Open($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
        try { $output.Write($files[$name], 0, $files[$name].Length) }
        finally { $output.Dispose() }
    }
    $pending = [Collections.Generic.Stack[IO.DirectoryInfo]]::new()
    $pending.Push($target)
    while ($pending.Count) {
        foreach ($item in $pending.Pop().EnumerateFileSystemInfos()) {
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Extracted link rejected.' }
            if ($item -is [IO.DirectoryInfo]) {
                if (!$folders.Remove($item.FullName)) { throw 'Unexpected extracted folder.' }
                $pending.Push($item)
            } else {
                $name = $item.FullName.Substring($base.Length + 1).Replace('\','/')
                if (!$hashes.ContainsKey($name) -or $item.Length -ne $files[$name].Length -or
                    (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash -ne $hashes[$name]) {
                    throw 'Unexpected or modified extracted file.'
                }
                $null = $hashes.Remove($name)
            }
        }
    }
    if ($hashes.Count -or $folders.Count) { throw 'Incomplete extracted transfer.' }
    [pscustomobject]@{ KitPath = $base; Briefing = $briefing; Count = $count; Source = $revision }
}

function Confirm-AndExtractZip([byte[]]$Payload) {
    if (!$Payload -or $Payload.Length -gt $maxArchive -or (Get-TransferHash $Payload) -ne $digest) {
        throw 'ZIP SHA-256 does not match the approved digest. No extraction or upload.'
    }
    $options = @{}
    if ($Receive) { $options.RequestedBriefing = $Briefing.IsPresent }
    $result = Expand-CheckedTransfer -Bytes $Payload -Destination $destinationPath @options
    Write-Host "Verified the approved ZIP and $($result.Count) extracted files. Source $($result.Source)."
    Write-Host "Kit folder  $($result.KitPath)"
    return $result
}

$client = $null
$code = 1
try {
    if (($Receive -and ($VerifyOnly -or $PackagePath)) -or ($Briefing -and !$Receive)) {
        throw 'Use -Receive [-Briefing] for a download, or -PackagePath with an optional -VerifyOnly for a local ZIP.'
    }
    if (!$Receive) { $PackagePath = Read-TransferValue $PackagePath 'Local path to the original transfer ZIP' }
    $digest = (Read-TransferValue $ExpectedSha256 'Approved ZIP SHA-256 from a separate trusted record').ToLowerInvariant()
    if ($digest -cnotmatch '\A[0-9a-f]{64}\z') { throw 'The approved SHA-256 must contain exactly 64 hexadecimal characters.' }
    if (!$Destination) { $Destination = Join-Path $HOME ('rke2-review-' + [Guid]::NewGuid().ToString('N')) }
    $destinationPath = Get-LocalTransferPath $Destination
    if ([IO.Directory]::Exists($destinationPath) -or [IO.File]::Exists($destinationPath)) {
        throw 'Destination already exists. Choose a new folder name.'
    }
    if (!$Receive) {
        $payload = Read-TransferZip (Get-LocalTransferPath $PackagePath)
        $receipt = Confirm-AndExtractZip $payload
        $isBriefing = $receipt.Briefing
    } else { $isBriefing = $Briefing.IsPresent }
    if (!$VerifyOnly) {
        $fileName = if ($isBriefing) { 'rke2-windows-transfer-briefing.zip' } else { 'rke2-windows-transfer.zip' }
        $sum = [Text.Encoding]::ASCII.GetBytes("$digest  $fileName`n")
        $ArtifactoryUrl = Read-TransferValue $ArtifactoryUrl 'Artifactory service URL (https://host/artifactory)'
        $Repository = Read-TransferValue $Repository 'Generic local repository key'
        $endpoint = Get-TransferEndpoint $ArtifactoryUrl $Repository $Folder $digest
        $operation = if ($Receive) { 'Download' } else { 'Publish' }
        Write-Host "$operation  $endpoint/$fileName"
        if (!$NonInteractive -and (Read-Host 'Check the host and path. Continue? [y/N]') -notin @('y','yes')) {
            throw 'Cancelled before connecting to Artifactory.'
        }
        if ($AuthMode -eq 'Basic') {
            $Username = Read-TransferValue $Username 'JFrog username'
            if ($Username -match '[:\x00-\x1f\x7f]') { throw 'Invalid Basic authentication username.' }
        }
        if (!$AccessToken -and !$NonInteractive) { $AccessToken = Read-Host 'JFrog access token' -AsSecureString }
        if (!$AccessToken -or !$AccessToken.Length) { throw 'Supply a secure JFrog access token.' }
        $client = New-TransferClient $AccessToken $AuthMode $Username
        if ($Receive) {
            $remoteSum = Invoke-TransferRequest -Method GET -Name 'SHA256SUMS.txt'
            if ((Get-TransferHash $remoteSum) -ne (Get-TransferHash $sum)) {
                throw 'Published checksum file differs from the approved digest or package variant.'
            }
            $payload = Invoke-TransferRequest -Method GET -Name $fileName
            $receipt = Confirm-AndExtractZip $payload
            Write-Host 'Download verified and extracted. No deployment started.'
        } else {
            Publish-TransferPair -Name $fileName -ZipData $payload -SumData $sum
            Write-Host "Publication verified  $endpoint/$fileName"
        }
    } else { Write-Host 'Offline verification complete. No network requests made.' }
    Write-Host "ZIP SHA-256  $digest"
    $code = 0
} catch {
    [Console]::Error.WriteLine("Transfer stopped. $($_.Exception.Message)")
} finally {
    if ($null -ne $client) { $client.Dispose() }
    $AccessToken = $null
}
exit $code
