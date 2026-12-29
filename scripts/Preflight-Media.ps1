# Shared Windows host and media probes for standalone validation and deployment.
# The caller supplies the resolved settings, credentials and result list.

function Test-PreflightPlatform {
    if ([IO.Path]::DirectorySeparatorChar -ne '\') {
        Add-Result 'Host' 'Platform' WARN 'Running outside Windows. Repeat with the actual Windows jump server account.'
    } elseif (![Environment]::Is64BitOperatingSystem) {
        Add-Result 'Host' 'Platform' FAIL 'Use a 64-bit Windows host for the Windows x64 toolchain.'
    } else {
        Add-Result 'Host' 'Platform' PASS "64-bit Windows, PowerShell $($PSVersionTable.PSVersion)."
    }
}

function Test-CacheAccess {
    $probe = $null
    try {
        $null = [IO.Directory]::CreateDirectory($CacheDirectory)
        $probe = Join-Path $CacheDirectory ([guid]::NewGuid().ToString('N') + '.probe')
        $handle = [IO.File]::Open($probe, 'CreateNew', 'ReadWrite', 'None')
        try { $handle.WriteByte(1) } finally { $handle.Dispose() }
        [IO.File]::Delete($probe)
        Add-Result 'Host' 'Cache' PASS 'Can create, write and remove files in the configured cache.'
        return $true
    } catch {
        Add-Result 'Host' 'Cache' FAIL 'Choose a private, writable cache with create and delete access.'
        return $false
    }
}

function Test-CacheSpace {
    try {
        $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($CacheDirectory))
        $available = $drive.AvailableFreeSpace
        $scope = if ($VerifyMedia) { 'all selected plans' } else { 'the largest selected run' }
        $detail = '{0:N1} GiB free, approximately {1:N1} GiB needed for {2} before overhead.' -f ($available/1GB), ($script:requiredCacheBytes/1GB),$scope
        if ($available -lt $script:requiredCacheBytes) {
            Add-Result 'Host' 'Cache space' FAIL "$detail Free space or select another cache."
        } elseif (@($results | Where-Object { $_.scope -in 'ISO','Import' -and $_.status -ne 'PASS' }).Count) {
            Add-Result 'Host' 'Cache space' WARN "$detail Confirm the estimate after resolving media checks."
        } else {
            Add-Result 'Host' 'Cache space' PASS $detail
        }
    } catch { Add-Result 'Host' 'Cache space' WARN 'Check free space on the cache volume manually, including temporary conversion files.' }
}

function Get-PreflightTool([string]$Tool, [string]$Filename) {
    $artifact = $settings[$Tool + 'Artifact']
    $pin = $settings[$Tool + 'Sha256']
    if (!$artifact) { return $null }
    try {
        $info = Get-PreflightArtifactInfo -Artifact $artifact -Pin $pin -Filename $Filename -Tool
        if (!$StageTools -and !$info.Cached) {
            Add-Result 'JFrog' $Tool FAIL 'Approved tool is reachable but not cached. Re-run with -StageTools to download and verify it.'
            return $null
        }
        $file = Join-Path (Join-Path $CacheDirectory $pin.ToLowerInvariant()) $Filename
        if (!$info.Cached) { $file = Get-CachedFile $artifact $pin $Filename }
        Add-Result 'JFrog' $Tool PASS 'Approved tool file is available and its SHA-256 matches the configured pin.'
        return $file
    } catch {
        Add-Result 'JFrog' $Tool FAIL (Get-MediaFailure $_)
        return $null
    }
}

function Initialize-PreflightTools {
    # Keep the same PATH order and tool precedence as Deploy-Windows.ps1.
    foreach ($tool in 'Kubectl','Virtctl') {
        if (!$settings[$tool+'Artifact']) { continue }
        $exe = Get-PreflightTool $tool ($tool.ToLowerInvariant()+'.exe')
        if ($exe) {
            $env:PATH = [IO.Path]::GetDirectoryName($exe) + [IO.Path]::PathSeparator + $env:PATH
        } else {
            $script:clientsReady = $false
        }
    }
    try {
        if (!$PythonExe -and $settings['PythonArtifact']) {
            $archive = Get-PreflightTool 'Python' 'python-embed.zip'
            if (!$archive) { return }
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            $script:runtimeDir = Join-Path $CacheDirectory ('preflight-' + [Guid]::NewGuid().ToString('N'))
            [IO.Compression.ZipFile]::ExtractToDirectory($archive, $script:runtimeDir)
            $script:PythonExe = Join-Path $script:runtimeDir 'python.exe'
        }
        $candidate = Find-Python
        $version = & $candidate -I -X utf8 -c 'import sys, ssl, json, hashlib, tarfile, xml.etree.ElementTree; print(sys.version.split()[0]); sys.exit(0 if sys.version_info >= (3,9) else 1)' 2>$null
        if ($LASTEXITCODE -ne 0 -or !$version) { throw 'version' }
        $script:python = $candidate
        Add-Result 'Host' 'Python' PASS "Python $version with required standard library modules."
    } catch {
        Add-Result 'Host' 'Python' FAIL 'Install Python 3.9+ or configure the approved embeddable ZIP, then check PATH and execution rights.'
    }
}

function Test-ImportTools {
    try {
        $qemu = Find-QemuImg
        $version = & $qemu --version 2>$null
        if ($LASTEXITCODE -ne 0 -or !$version -or @($version)[0] -notmatch 'qemu-img version ([\d.]+)') { throw 'version' }
        $qemuVersion = $Matches[1]
        $help = (& $qemu --help 2>$null) -join ' '
        if ($LASTEXITCODE -ne 0 -or $help -notmatch '\bvmdk\b' -or $help -notmatch '\bqcow2\b') { throw 'formats' }
        $script:qemu = $qemu
        Add-Result 'Import' 'QEMU' PASS "qemu-img $qemuVersion supports VMDK and QCOW2."
    } catch {
        Add-Result 'Import' 'QEMU' FAIL 'Install an approved qemu-img with VMDK and QCOW2 support. Check QemuImgExe, PATH and DLLs.'
    }
}

function Get-MediaFailure($Failure) {
    # Only display deliberate diagnostic strings. Native exceptions can include
    # URLs, HTTP headers, JSON or other data that should not reach a CI report.
    if ($Failure.Exception -is [System.Management.Automation.RuntimeException] -and
        $Failure.Exception.WasThrownFromThrowStatement -and $Failure.TargetObject -is [string]) {
        return $Failure.TargetObject
    }
    return 'Check the Artifactory settings, repository read permissions and private cache access.'
}

function Add-PreflightMediaEstimate([long]$Bytes) {
    # A normal check compares alternative deployments. Deep verification stages
    # all selected media, so reserve the sum of their conservative estimates.
    if ($VerifyMedia) { $script:requiredCacheBytes += $Bytes }
    else { $script:requiredCacheBytes = [Math]::Max([long]$script:requiredCacheBytes, $Bytes) }
}

function Get-PreflightOvfDisk([byte[]]$Bytes, [string]$Digest) {
    if (!$python -or ![IO.File]::Exists($importHelper)) {
        throw 'Python and prepare_import.py are required to check the OVF and its VMDK.'
    }
    $file = Join-Path $CacheDirectory ('preflight-' + [Guid]::NewGuid().ToString('N') + '.ovf')
    try {
        $stream = [IO.File]::Open($file, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    } catch { throw 'Unable to write the temporary OVF in the private cache. Check permissions and space.' }
    try {
        try { $stream.Write($Bytes, 0, $Bytes.Length) } finally { $stream.Dispose() }
        Assert-FileHash $file $Digest
        try {
            $json = & $python -I -X utf8 $importHelper --source $file --list-files 2>$null
            if ($LASTEXITCODE -ne 0) { throw 'Parser rejected the descriptor.' }
            [array]$names = ($json -join [Environment]::NewLine) | ConvertFrom-Json
            if ($names.Count -ne 1 -or $names[0] -isnot [string] -or
                $names[0] -notmatch '^[a-z0-9_][a-z0-9_(). -]{0,164}\.vmdk\z' -or
                $names[0] -match '^(?:con|nul|aux|prn|com[0-9]|lpt[0-9]) *\.') {
                throw 'Unsupported VMDK reference.'
            }
            return $names[0]
        } catch { throw 'Expected a UTF-8 OVF with one VM and one safe sibling VMDK. Review IMPORT.md.' }
    } finally { [IO.File]::Delete($file) }
}

function Get-PreflightArtifactInfo([string]$Artifact, [string]$Pin, [string]$Filename, [switch]$Tool) {
    $key = Get-ArtifactKey $Artifact
    if ($script:artifactProblem) { throw $script:artifactProblem }
    $origin = 'Using the configured SHA-256'
    if (!$Pin -and !$Tool) {
        $Pin = Get-RepositoryHash $key
        $origin = 'Using JFrog SHA-256 metadata'
    }
    if ($Pin -notmatch '^[a-f0-9]{64}\z') { throw 'Configure an approved 64-character SHA-256 digest.' }
    $descriptor = $null
    $response = Request-Artifact -Key $key
    try {
        $type = $response.Content.Headers.ContentType
        if ($type -and $type.MediaType -in @('text/html','application/json','application/problem+json')) {
            throw 'JFrog returned a web page or JSON instead of the requested file. Check the direct service URL.'
        }
        $length = $response.Content.Headers.ContentLength
        if ($null -ne $length -and $length -le 0) { throw 'The JFrog file is empty.' }
        if ($response.Headers.Contains('X-Checksum-Sha256')) {
            if (($response.Headers.GetValues('X-Checksum-Sha256') -join '') -ne $Pin) {
                throw 'The JFrog SHA-256 response header differs from the expected digest. Verify the release.'
            }
            $origin += ' (response header matches)'
        }
        # Only a small, authenticated OVF descriptor is needed to locate its disk.
        if ($Filename -eq 'source.ovf') {
            try {
                if ($length -gt 4MB) { throw 'OVF too large.' }
                if (!$response.Content.LoadIntoBufferAsync(4MB).Wait(30000)) { throw 'Read timeout.' }
                $descriptor = $response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
                if (!$descriptor.Length -or $descriptor.Length -gt 4MB) { throw 'Invalid descriptor size.' }
                $length = $descriptor.Length
            } catch { throw 'Unable to read the OVF descriptor. Check connectivity and the 4 MiB limit.' }
        }
    } finally { $response.Dispose() }

    $path = Join-Path (Join-Path $CacheDirectory $Pin.ToLowerInvariant()) $Filename
    $cached = [IO.File]::Exists($path)
    if ($cached) {
        if ($Filename -match '\.iso$') { $null = Get-PreflightLocalIso $path $Pin }
        else { Assert-FileHash $path $Pin }
        $actual = [IO.FileInfo]::new($path).Length
        if ($length -and $actual -ne $length) { throw 'JFrog and the pinned cache have different lengths.' }
        $length = $actual
        $origin += '. Cached SHA-256 verified'
    }
    $diskName = $null
    if ($null -ne $descriptor) {
        $diskName = Get-PreflightOvfDisk $descriptor $Pin
        $origin += '. Verified the OVF and its single disk reference'
    }
    $detail = if ($length) { "$length bytes" } else { 'unknown file length' }
    return [pscustomobject]@{
        Size = [long]$length
        Needed = $(if ($cached) { 0 } else { [long]$length })
        Hash = $Pin
        Cached = $cached
        DiskName = $diskName
        Message = "JFrog read access confirmed ($detail). $origin."
    }
}

function Get-PreflightLocalIso([string]$File, [string]$Pin) {
    $path = Get-LocalPath $File
    if ($path -notmatch '\.iso$' -or ![IO.File]::Exists($path)) { throw 'Provide an existing local .iso file.' }
    # Same sector range and accepted ISO/UDF identifiers as deploy.py.
    $stream = [IO.File]::OpenRead($path)
    try {
        $size = $stream.Length
        $id = [byte[]]::new(5)
        $found = $false
        for ($sector = 16; $sector -lt 32; $sector++) {
            $stream.Position = $sector * 2048 + 1
            if ($stream.Read($id, 0, 5) -ne 5) { break }
            if ([Text.Encoding]::ASCII.GetString($id) -cin @('CD001','BEA01','NSR02','NSR03')) {
                $found = $true
                break
            }
        }
        if (!$found) { throw 'No ISO/UDF signature in the local file. Verify the installation media.' }
    } finally { $stream.Dispose() }
    $digest = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
    if ($Pin -and $digest -ne $Pin) { throw 'Local ISO SHA-256 mismatch. Verify the approved release.' }
    $integrity = if ($Pin) { 'matched the approved SHA-256' } else { 'computed SHA-256 without a pin' }
    return [pscustomobject]@{
        Size = $size; Needed = 0; Hash = $digest
        Message = "Local ISO/UDF signature found ($size bytes), $integrity. JFrog bypassed for this file."
    }
}

function Test-DeploymentMedia([string]$RequestedGiB = $DiskSize, [switch]$PinDownloads) {
    # Deploy uses the same digests for staging that were approved by these probes.
    # Only the in-memory settings are changed, never the jump server configuration.
    if ($Source -in @('iso','both')) {
        $hashes = @{}
        [long]$pair = 0
        foreach ($kind in @('Windows','VirtIO')) {
            $media = if ($kind -eq 'Windows') { $WindowsIso } else { $VirtioIso }
            $filename = if ($kind -eq 'Windows') { 'windows.iso' } else { 'virtio-win.iso' }
            $pin = $settings[$kind + 'Sha256']
            try {
                if ($media) {
                    $info = Get-PreflightLocalIso $media $pin
                } else {
                    $artifact = $settings[$kind + 'Artifact']
                    if (!$artifact -or $artifact -notmatch '\.iso$') { throw 'Configure a repository-relative .iso path.' }
                    $info = Get-PreflightArtifactInfo $artifact $pin $filename
                }
                $pair += $info.Needed
                if ($kind -eq 'Windows') { $script:windowsBytes = $info.Size }
                else { $script:virtioBytes = $info.Size }
                $hashes[$kind] = $info.Hash
                if ($PinDownloads) { $settings[$kind + 'Sha256'] = $info.Hash }
                $status = if ($info.Size) { 'PASS' } else { 'WARN' }
                Add-Result 'ISO' "$kind ISO" $status $info.Message
            } catch { Add-Result 'ISO' "$kind ISO" 'FAIL' (Get-MediaFailure $_) }
        }
        if ($hashes.Count -eq 2 -and $hashes['Windows'] -eq $hashes['Virtio']) {
            Add-Result 'ISO' 'Media identity' 'FAIL' 'The Windows and VirtIO ISOs are identical. Check the paths and pins.'
        }
        Add-PreflightMediaEstimate $pair
    }

    if ($Source -notin @('import','both')) { return }
    if (!$profiles.Count -or ($ImportProfile -and !$profiles.ContainsKey($ImportProfile))) {
        Add-Result 'Import' 'Import profile' 'FAIL' 'Configure ImportProfiles and choose a known profile from the trusted JSON.'
        return
    }
    foreach ($name in ($profiles.Keys | Sort-Object)) {
        if ($ImportProfile -and $name -ne $ImportProfile) { continue }
        $spec = $profiles[$name]
        $issues = @()
        if ($spec['Firmware'] -notin @('bios','uefi','secure-uefi')) { $issues += 'Choose bios, uefi or secure-uefi.' }
        if ($spec['DiskBus'] -notin @('virtio','scsi','sata')) { $issues += 'Choose virtio, scsi or sata.' }
        if (!$spec['BootDriverReady']) { $issues += 'Confirm the Windows boot driver before setting BootDriverReady to true.' }
        $artifact = $spec['Artifact']
        if ($artifact -match '\.ova$' -and $spec['DiskSha256']) { $issues += 'Remove DiskSha256 from the OVA profile.' }
        if ($issues.Count) { Add-Result 'Import' "$name settings" 'FAIL' ($issues -join ' ') }
        else {
            Add-Result 'Import' "$name settings" 'PASS' "Firmware $($spec['Firmware']), disk bus $($spec['DiskBus']). Boot driver readiness is operator-confirmed."
        }
        $label = "$name export"
        try {
            if (!$artifact -or $artifact -notmatch '\.ov[af]$') { throw 'Provide the repository path to an .ovf or .ova.' }
            $ova = $artifact -match '\.ova$'
            $file = if ($ova) { 'source.ova' } else { 'source.ovf' }
            $info = Get-PreflightArtifactInfo $artifact $spec['Sha256'] $file
            if ($PinDownloads) { $spec['Sha256'] = $info.Hash }
            $status = if ($info.Size) { 'PASS' } else { 'WARN' }
            Add-Result 'Import' $label $status $info.Message
            # Estimate a single conversion, including extraction space for an OVA.
            [long]$bytes = $info.Needed
            # Test-InputValues reports invalid sizes separately. Still probe the
            # companion VMDK when the requested target capacity needs fixing.
            if ($RequestedGiB -match '^[1-9][0-9]{0,8}\z') { $bytes += [long]$RequestedGiB * 1GB }
            if ($ova) {
                $bytes += $info.Size
            } else {
                $label = "$name VMDK"
                $diskPath = $artifact.Substring(0, $artifact.LastIndexOf('/') + 1) + $info.DiskName
                $disk = Get-PreflightArtifactInfo $diskPath $spec['DiskSha256'] $info.DiskName
                if ($PinDownloads) { $spec['DiskSha256'] = $disk.Hash }
                $status = if ($disk.Size) { 'PASS' } else { 'WARN' }
                Add-Result 'Import' $label $status $disk.Message
                $bytes += $disk.Needed + $info.Size
            }
            Add-PreflightMediaEstimate $bytes
        } catch { Add-Result 'Import' $label 'FAIL' (Get-MediaFailure $_) }
    }
}
