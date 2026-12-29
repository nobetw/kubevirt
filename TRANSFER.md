# Transfer the Windows deployment kit to a corporate zone

Use the deployment ZIP for the smallest handoff. It contains readable source files, deployment and packaging workflows, manifests, guides, tests and the placeholder JFrog configuration. It has no installer, guest disk or preconfigured access. The briefing option adds the PowerPoint and both diagrams in PNG, SVG and PDF. The deployment-only README still references those optional graphics.

**Before crossing each boundary**, use the approved transfer service and malware scanning process for that zone. If your organization requires signed releases or scripts, use its signing and review process. Have the recipient obtain the approved ZIP digest through a trusted channel separate from the transferred files. Local packaging and offline checks make no network requests. Use the [Artifactory handoff](#publish-the-verified-zip-from-the-corporate-laptop) for a verified upload and read-only download.

## 1. Build from the reviewed project root

Use Python 3.9 or newer with the standard library. On Windows substitute `py -3` or `python` for `python3`.

```bash
python3 -I scripts/package_transfer.py list
python3 -I scripts/package_transfer.py build
```

With a Git checkout at this root, the builder reads only the listed files committed at `HEAD`. It ignores staged, unstaged and untracked edits. Review the commit, including the builder you run, before packaging. Use a clean checkout. Commit any intended changes first. The script stops if a required file is missing from that commit. In a source folder with no `.git` at this root it uses the listed files on disk and records `local-snapshot`. Review those files separately. A nested subdirectory of a larger repository also uses snapshot mode.

| Transfer choice | Build command | Files under `dist/` |
|---|---|---|
| Deployment only | `python3 -I scripts/package_transfer.py build` | `rke2-windows-transfer.zip` and `rke2-windows-transfer.zip.sha256` |
| Deployment plus slides and diagrams | `python3 -I scripts/package_transfer.py build --include-briefing` | `rke2-windows-transfer-briefing.zip` and `rke2-windows-transfer-briefing.zip.sha256` |

Add `--include-briefing` to `list` to preview the larger package. Each successful build replaces that variant in `dist/`. Use only the output of a successful run. The printed digest covers the ZIP itself. Record it with the source revision, review decision and target zone in your approved release record.

The builder uses an explicit file list. It excludes Git history, kubeconfigs, `.env` files, private jump-server configs, preflight reports, cached tools, VM images, earlier ZIPs and the generated HTML with embedded downloads. It rejects links, unexpected changes to the example or selected presentation assets, and common credential patterns in source files. Pattern checks are limited. Review the source and run your normal security and data-loss checks. The archive is unencrypted and unsigned. Keep credentials and licensed media in the destination environment.

## 2. Alternative build from GitHub Actions

If GitHub.com is approved for the source, commit the project including `.github/workflows/package-transfer.yml`. From **Actions**, choose **Package Windows Server transfer** and **Run workflow**, select a reviewed branch, and optionally select **Include the executive briefing**. The [manual workflow](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow) must exist on the default branch to appear there.

This job uses an Ubuntu GitHub-hosted runner and read-only repository access. It does not need the jump server, private deployment environment or deployment secrets. It publishes only the selected ZIP and its SHA-256 file in a [run artifact](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/download-workflow-artifacts) named `rke2-windows-transfer-<run_id>-<run_attempt>` with seven-day retention requested.

Check the commit and **inner ZIP** digest in the trusted run summary. Extract the outer GitHub artifact on the source side. Send the inner deployment ZIP and its checksum file through the approved channel. The wrapper archive has a different digest. For restricted zones or GitHub Enterprise Server installations where the pinned actions are unavailable, use the offline build above.

## 3. Verify at the corporate laptop and again in the destination zone

Transfer the same ZIP intact at each hop. Obtain its expected 64-character SHA-256 from the independently approved record. A matching checksum file travelling beside the ZIP can catch copying errors, but anyone replacing both could also replace that checksum.

On Windows, open PowerShell in the incoming folder. Change the name for the briefing variant. Use a new, local destination approved by your organization. This block [checks the digest](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.utility/get-filehash?view=powershell-5.1) **before** [extracting](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.archive/expand-archive?view=powershell-5.1). It does not run any packaged code.

```powershell
$ErrorActionPreference = 'Stop'
$zip = (Get-Item -LiteralPath '.\rke2-windows-transfer.zip').FullName
$expected = (Read-Host 'Approved ZIP SHA-256 from the release record').Trim()
$actual = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
if ($expected -notmatch '^[0-9a-fA-F]{64}$' -or $actual -ne $expected) {
    throw 'Stop. The archive does not match the approved digest.'
}
$destination = Join-Path $HOME ('rke2-review-' + [guid]::NewGuid().ToString('N'))
Expand-Archive -LiteralPath $zip -DestinationPath $destination
$kit = Join-Path $destination 'rke2-windows'
Get-Content -LiteralPath (Join-Path $kit 'SOURCE.txt')
Write-Output $kit
```

Confirm the displayed source commit or approved snapshot and variant. After review and permission to run the scripts, use that same console to validate every extracted file before editing anything. The verifier requires only Windows PowerShell 5.1 or PowerShell 7. Do this before creating a Git repository, configuration, cache or report inside that directory.

```powershell
Set-Location -LiteralPath $kit
& .\scripts\Test-Transfer.ps1
if ($LASTEXITCODE -ne 0) { throw 'Stop. Extracted file verification failed.' }
```

The verifier checks `MANIFEST.sha256` and rejects missing, altered or unexpected files, path collisions and links. If a check fails, stop. Reacquire the approved ZIP and digest, scan them and extract into a new directory. If a transfer policy blocks a file or script, use your corporate software intake process. Preserve the original ZIP for the next approved hop.

On macOS or Linux with a separate trusted checkout of the same release, you can verify the archive without extracting it. Replace the digest placeholder with the approved value.

```bash
python3 -I scripts/package_transfer.py verify dist/rke2-windows-transfer.zip --sha256 'APPROVED_DIGEST'
```

## Publish the verified ZIP from the corporate laptop

Use this route when your organization approves Artifactory for the handoff. The standalone `scripts/Publish-WindowsTransfer.ps1` comes from the reviewed source repository. Distribute it separately to the laptop and jump server through your approved software channel. Check its signature or digest against your own approved release record before running it. It runs on PowerShell 7 or Windows PowerShell 5.1 with a current .NET Framework. It needs no administrator rights, Python, JFrog CLI or Kubernetes credentials.

**Use the inner transfer ZIP.** The tool accepts the original deployment-only and briefing ZIPs created by `scripts/package_transfer.py`. The GitHub artifact wrapper, the separate general guide download and a manually recompressed folder have different layouts. Keep the approved ZIP SHA-256 from the secure release record. A hash downloaded alongside the ZIP cannot independently establish its origin.

### Laptop setup

Use an existing local Generic repository. Confirm the HTTPS service URL with your administrator, including its context path, often `/artifactory`. Install your enterprise CA through normal IT procedures if needed. Give the laptop token **Read and Deploy/Cache** on the target folder and exclude Delete/Overwrite. Give the jump server **Read** only. See [JFrog's permission guidance](https://docs.jfrog.com/installation/docs/self-managed-hardening-guide) and [access token documentation](https://docs.jfrog.com/administration/docs/access-tokens).

Open PowerShell where the reviewed script and transfer ZIP are stored. An interactive run prompts for the ZIP, approved digest, Artifactory URL and repository. It displays the exact target and asks for confirmation before connecting. The token prompt hides input. The default repository folder is `kubevirt/windows`.

```powershell
.\Publish-WindowsTransfer.ps1
```

For an offline check, use the following instead. The script creates a fresh local folder below your profile and prints the path. You can specify a new folder name with `-Destination` under an existing private local directory. Each invocation requires a fresh output location.

```powershell
.\Publish-WindowsTransfer.ps1 -VerifyOnly -PackagePath .\rke2-windows-transfer.zip
```

For a repeatable upload, change the example settings. The script prompts for the approved SHA-256 and token. For the briefing variant, select the ZIP whose name ends in `-briefing.zip`. The uploader detects the variant from its contents.

```powershell
$target = @{
    ArtifactoryUrl = 'https://jfrog.example.invalid/artifactory'
    Repository     = 'generic-local'
    Folder         = 'team/windows-server'
}
.\Publish-WindowsTransfer.ps1 @target -PackagePath .\rke2-windows-transfer.zip
if ($LASTEXITCODE -ne 0) { throw 'Publication failed. Inspect the result before retrying.' }
```

The script checks the supplied digest, ZIP layout, exact filenames and manifest in memory. It extracts only the expected files and hashes them on disk before contacting JFrog. It executes no content from the archive. It [uploads](https://docs.jfrog.com/artifactory/reference/deployartifact) the original verified ZIP, then `SHA256SUMS.txt`. Both use the `X-Checksum-Sha256` header. It [retrieves](https://docs.jfrog.com/artifactory/reference/retrieveartifact) each uploaded object again and verifies its bytes. The extracted files remain local for review. No credentials, workstation files or reports are added.

The published path is `<repository>/<folder>/<full-lowercase-ZIP-SHA256>/<canonical-ZIP-name>`. Record the verified URL and provide the jump-server operator with the approved digest independently. Only release the package after exit code `0`. The checksum file is a separate completion check, not the source of trust.

### Receive on the jump server

Use the same reviewed standalone script, URL, repository and folder, with a read-only token. Provide the same independently approved digest at the prompt. Add `-Briefing` when receiving the larger kit.

```powershell
$target = @{
    ArtifactoryUrl = 'https://jfrog.example.invalid/artifactory'
    Repository     = 'generic-local'
    Folder         = 'team/windows-server'
}
.\Publish-WindowsTransfer.ps1 @target -Receive
if ($LASTEXITCODE -ne 0) { throw 'Stop. The transfer was not verified.' }
```

Receive mode checks the published checksum text, downloads the ZIP, compares its digest, validates every member and extracts to a fresh local directory. It issues only GET requests. Use the printed `Kit folder` for [jump-server setup](WINDOWS-JUMP.md#first-run). No VM deployment starts.

### Authentication and recovery

- The default is Bearer authentication. If your site requires Basic authentication with a reference token, add `-AuthMode Basic -Username your-user`. Enter the token at the secure prompt. Never paste credentials into a URL or command line.
- For unattended runs supply `-NonInteractive`, `-ExpectedSha256`, all source and target settings, and `-AccessToken` as a SecureString from an approved secret provider. This also skips the destination confirmation. The script does not automatically use tokens from the environment.
- If a check fails, the script exits with code `1`. A failure after extraction can leave a local folder. Treat that attempt as incomplete. Check the message and retry with a fresh destination. The script never deletes previous files.
- A retry checks both remote objects before writing. It skips matching objects and stops on different content. An interrupted upload can leave the ZIP without a checksum. Rerun with the same approved ZIP to finish the missing step. The repository permission restriction protects against concurrent overwrites.
- Redirects are refused. HTTP 401 or 403 calls for a token and permission check. Verify the direct service URL, repository and digest if a download returns 404. For a conflict or read-back mismatch, stop and contact the repository owner. The script limits transfers to 8 MiB per response and two minutes per request.


## 4. Prepare the destination

- For the Windows jump server, follow [First run](WINDOWS-JUMP.md#first-run) from the verified folder. Copy the example to `$HOME\jump-server.json` **outside** the kit. Configure approved internal JFrog URLs, pinned media hashes, trusted certificates, scoped kubeconfig and tools there. Supply credentials using the approved secret mechanism. Retrieve Windows and VirtIO ISOs or an approved OVF/OVA from inside the zone.
- For a corporate repository, review and import the source tree including the hidden `.github` directory through your normal change process. Keep `SOURCE.txt` and `MANIFEST.sha256` with your release record. They are generated for this transfer. Configure [runner and environment controls](AUTOMATION.md#set-up-github-actions) inside the zone before enabling deployment.
- Run [Windows preflight](WINDOWS-JUMP.md#run-the-preflight) under the deployment identity. Transfer verification covers the files only. Every deployment repeats the mandatory environment checks. A failed check blocks cluster changes.

## Maintaining the package

The file list, pinned public example and optional asset hashes live in `scripts/package_transfer.py`. When approved content changes, review the change and update only the relevant entries or pins in the same commit. If you change the file list, update the matching allowlist in the separately distributed publisher and run the offline tests in `tests/Test-TransferPublish.ps1`. Keep site-specific settings out of the example. Test a build and verify it on a fresh extraction. The package builder and the transfer checks require no access to the cluster.

