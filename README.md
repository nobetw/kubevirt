# Deploy Windows Server on RKE2 with KubeVirt

Build a deployment kit from a reviewed repository, transfer it through a corporate laptop and JFrog Artifactory, then use a Windows jump server to provision a Windows Server VM on RKE2. The jump server is the management host. The VM runs on a Linux worker with KVM.

| What you need | Where to start |
|---|---|
| Copyable commands for a prepared environment | [Quick start](QUICKSTART.md) |
| Complete corporate procedure, permissions and recovery | [Deploy through the Windows jump server](#deploy-through-the-windows-jump-server) |
| RKE2 cluster setup or a manual ISO install from macOS or Linux | [Cluster checks](#check-the-cluster) and [version selection](#choose-your-versions) |
| An export with several disks or missing boot drivers | [Manual VMware migration](IMPORT.md) |
| Direct CLI or deployment workflow configuration | [Automation guide](AUTOMATION.md) |

Use **one provisioning method per VM**. The corporate procedure covers both fresh ISO installs and single-disk OVF/OVA imports. The examples use upstream KubeVirt and CDI, an IPv4 pod network, and Windows Server 2025 or 2022. No Windows worker, Multus network or public IP is required.

**Guide map**  
[Transfer and deploy](#deploy-through-the-windows-jump-server) · [Recovery](#recover-a-corporate-deployment) · [OVF or OVA](#import-an-existing-vm) · [Cluster checks](#check-the-cluster) · [Versions](#choose-your-versions) · [Add-ons](#install-the-add-ons) · [Media](#get-the-installation-media) · [Storage and VM](#create-the-disks-and-vm) · [Uploads](#upload-both-isos) · [Windows Setup](#install-windows) · [Cold start](#switch-to-disk-only-boot) · [RDP](#connect-over-rdp) · [Operations](#operate-and-recover-the-vm) · [Troubleshooting](#troubleshooting)

## What you will build

Build the [transfer kit](TRANSFER.md) from a reviewed commit. The corporate laptop checks the ZIP against an independently approved SHA-256 value, publishes the original ZIP and checksum to JFrog Artifactory, then downloads both to verify them. The Windows jump server uses read-only access to retrieve and verify the kit. Receiving the kit leaves RKE2 unchanged.

The [Windows jump server](WINDOWS-JUMP.md) can retrieve either the Windows and VirtIO ISOs or a single-disk OVF/OVA export from JFrog Artifactory. Run PowerShell directly or select the source in GitHub Actions. Both workflows route imports to the jump server. For a fresh installation, the Windows workflow fetches the ISOs from JFrog and the general workflow uses files staged on a Linux runner.

Every scripted deployment reruns preflight, even after a successful standalone check. A failed or incomplete check stops deployment before the script changes the cluster. Warnings allow deployment and need review. For both `preflight` and `deploy`, GitHub Actions publishes [the validation report](AUTOMATION.md#find-the-validation-report) as a run artifact on success or failure. Check guest startup separately.

**Diagram availability.** The full project and the briefing ZIP include both diagrams below. The smaller deployment ZIP omits the images and presentation. All deployment steps work without them.

![A reviewed GitHub commit becomes a ZIP. The corporate laptop verifies and uploads it to JFrog Artifactory. The Windows jump server retrieves it with read-only access, verifies it and extracts it. Preflight runs when deployment starts.](diagrams/windows-server-rke2.svg)

**Executive diagram** · [High-resolution PNG](diagrams/windows-server-rke2.png) · [PDF](output/pdf/windows-server-rke2.pdf) · [Editable SVG](diagrams/windows-server-rke2.svg)

The table shows the **scripted ISO installation** for `ws01`. The manual manifests use `windows-iso` and `virtio-iso` without the VM name prefix. An automated [import](IMPORT.md) uses one DataVolume for the existing Windows disk and defaults to the `winimport` namespace.

| Resource in `winlab` | Purpose | After installation |
|---|---|---|
| `ws01` | KubeVirt VirtualMachine (VM), 2 vCPUs and 8 GiB guest RAM | Start and stop manually |
| `ws01-windows-iso` | At least 12 GiB upload target, read-only SATA DVD, first in boot order | Detach, then optionally delete |
| `ws01-virtio-iso` | At least 2 GiB upload target, read-only SATA driver DVD | Detach, then optionally delete |
| `ws01-os` | 80 GiB blank VirtIO block disk, initially second in boot order | **Keep** as the only boot disk |

KubeVirt runs the guest in a `virt-launcher` pod on a Linux worker. The **VM** stores the configuration. Its **VirtualMachineInstance (VMI)** represents one running session. The **Containerized Data Importer (CDI)** prepares each disk from a DataVolume (DV) and a persistent volume claim (PVC). The files on `ws01-os` survive a normal stop and start.

The workstation or runner uploads the media through the CDI proxy. You can use the KubeVirt VNC console before Windows has a network driver or while an imported VM has no network adapter.

### Technical topology

![The corporate laptop publishes a ZIP from GitHub and its checksum to JFrog over HTTPS. The Windows jump server checks the ZIP hash and manifest after download. A separate deployment runs mandatory preflight, uploads VM media through CDI and starts a paused VM on RKE2. Failed checks block cluster changes. GitHub Actions publishes the report.](diagrams/windows-server-rke2-topology.svg)

**Technical diagram** · [High-resolution PNG](diagrams/windows-server-rke2-topology.png) · [PDF](output/pdf/windows-server-rke2-topology.pdf) · [Editable SVG](diagrams/windows-server-rke2-topology.svg)

The Windows client initiates the HTTPS download from Artifactory and checks each SHA-256 digest. The cluster does not need direct access to Artifactory for these downloads. The client sends the files to CDI through a temporary Kubernetes API port-forward.

- **Fresh ISO installation.** Upload both ISOs and attach them as virtual DVDs alongside the blank OS disk. Connect over VNC, unpause the VM, complete Windows Setup and shut down. Run `Finalize` to detach the DVDs and boot from the installed disk.
- **OVF/OVA import.** QEMU converts the prepared VMDK to QCOW2 on the jump server and verifies the converted disk before upload. Connect over VNC, unpause the VM and check sign-in, data and a restart with the network adapter absent. Skip `Finalize`. Follow the [cutover procedure](IMPORT.md) before enabling the network.

## Import an existing VM

Set `$source` to `'import'` in the jump-server steps below. In the [interactive deployment menu](WINDOWS-JUMP.md#choose-the-deployment-source), choose **2**. Both deployment workflows also accept `import`. An approved JFrog profile supplies the OVA or OVF and its single VMDK. The script converts, verifies and uploads the disk, then starts the VM paused with guest networking disabled. Confirm the Windows boot driver is ready before using this route.

For a manual VMware conversion, give `virt-v2v -i ova` either the OVA archive or the folder containing the OVF descriptor **and all referenced disks**. Use a signed VirtIO driver bundle when converting Windows. Verify each QCOW2 file and size its DataVolume for the full virtual capacity. The [import manifest](manifests/vm-import.yaml) uses an upload target in `winimport` and boots from the existing OS. It has no blank disk or installer DVD.

Follow the **[OVF and OVA import guide](IMPORT.md)** for the conversion commands, Windows jump server and JFrog steps, UEFI and BIOS settings, multi-disk mapping, isolated first boot and rollback. Complete the cluster checks and add-on setup below as needed. Skip the ISO procedure and `Finalize` for this VM.

> **Validation scope.** The automated tests use sample media and simulated services. Verify the transfer, deployment and Windows boot in your own environment before production use.

## Deploy through the Windows jump server

Start a new shell each time you change machines. Stop at the first error and use the [recovery table](#recover-a-corporate-deployment). The two Windows hosts use the same Artifactory service, repository, folder and approved ZIP digest. Their permissions differ. Record the source revision, package variant, approved digest and release URL together so the receiving operator can identify the exact release.

[Build](#2-build-one-release-from-the-repository) → [Transfer](#3-transfer-the-release-to-the-corporate-laptop) → [Publish](#4-publish-to-jfrog-from-the-laptop) → [Receive](#5-retrieve-and-verify-the-kit-on-the-jump-server) → [Configure](#6-configure-the-jump-server-and-vm-media) → [Validate](#7-set-the-target-and-check-readiness) → [Deploy](#8-review-the-plan-and-start-deployment) → [Verify Windows](#9-open-the-console-and-verify-the-guest)

### 1. Prepare the hosts and permissions

| Location | What must be ready |
|---|---|
| Repository or build host | A reviewed checkout, Git for a committed build, and Python 3.9 or newer. The packager uses the standard library. You can also use the manual packaging workflow. |
| Corporate laptop | A private local staging directory, PowerShell 7 or Windows PowerShell 5.1 with a current .NET Framework, trusted HTTPS access to Artifactory, and a scoped upload token. No cluster credentials are needed. |
| JFrog Artifactory | An existing **Generic local** repository and approved folder. Limit the laptop to Read and Deploy/Cache on this folder. Exclude Delete/Overwrite. Give the jump server Read only. See [JFrog permissions](https://docs.jfrog.com/installation/docs/self-managed-hardening-guide). |
| Windows jump server | The same PowerShell prerequisites, local space for extraction and media conversion, read access to the kit and required media, and a deployment identity with [scoped cluster permissions](AUTOMATION.md#access-checklist). |
| RKE2 | A [schedulable Linux AMD64 worker with KVM](#verify-the-worker), [working KubeVirt and CDI](#verify-both-services), the upload proxy, and [dynamic filesystem storage](#check-storage-and-policy) supporting ReadWriteOnce. |

**Distribute the publisher separately.** Obtain `scripts\Publish-WindowsTransfer.ps1` from the same reviewed source revision and deliver it to both Windows hosts using the approved software channel. The transfer kit and the GitHub packaging artifact exclude this script. Verify the publisher against an independent record before using it to check the ZIP. To display its hash on either host, run `Get-FileHash -Algorithm SHA256 .\Publish-WindowsTransfer.ps1` in its directory. If your organization requires signing, follow that process.

Use a private incoming directory such as `C:\Ops\Incoming` on each Windows host. Place the approved `Publish-WindowsTransfer.ps1` directly in that directory. Establish corporate CA trust in Windows. The publisher requires a direct HTTPS service URL and rejects redirects. The laptop and jump server need no Python or JFrog CLI for transfer. The later deployment step does require Python.

### 2. Build one release from the repository

**Local build.** Open a terminal at the reviewed project root. Inspect the local builder, source revision and package inventory before building. Replace `python3` with `py -3` on Windows.

```bash
git status --short
git rev-parse HEAD
python3 -I scripts/package_transfer.py list
python3 -I scripts/package_transfer.py build
```

Review any changes before proceeding. When the project root contains `.git`, the builder takes each file on its approved list from the commit at `HEAD`. Staged, unstaged and untracked files do not enter the ZIP. In an exported source folder without Git metadata, omit the two Git commands. The builder uses allowlisted files on disk and records `local-snapshot`. If your release process requires a commit, build from a checkout.

| Variant | Build selection | File under `dist/` | Jump-server switch |
|---|---|---|---|
| Deployment kit | `build` | `rke2-windows-transfer.zip` | `-Receive` |
| Kit with PowerPoint and both diagrams | `build --include-briefing` | `rke2-windows-transfer-briefing.zip` | `-Receive -Briefing` |

A successful build prints the source, variant, file count, ZIP path and SHA-256. It also writes a matching `.zip.sha256` file. The ZIP contains deployment scripts, manifests, workflows, tests, guides, the example JSON, `SOURCE.txt` and `MANIFEST.sha256`. It excludes VM media, kubeconfigs, private settings, cached binaries and deployment reports. Review the files and use the corporate scanning process. The ZIP is unsigned and unencrypted.

**GitHub Actions alternative.** When permitted, open **Actions → Package Windows Server transfer → Run workflow**. Choose the reviewed branch and optionally **Include the executive briefing**. The [manual workflow](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow) must exist on the default branch. Check the commit and inner ZIP digest in the trusted run summary. Download `rke2-windows-transfer-<run_id>-<run_attempt>` from **Artifacts** and extract the outer wrapper on the source side. Keep the inner ZIP intact. This job builds the kit only. Publishing to JFrog happens on the laptop.

### 3. Transfer the release to the corporate laptop

1. Record the **64-character ZIP SHA-256** in an independently trusted release record. Associate it with the revision and variant. Make that record available to both operators. A checksum traveling with the ZIP alone cannot establish its origin.
2. Transfer the selected ZIP and matching `.sha256` through the approved, scanned channel to the laptop's incoming directory. Keep the ZIP intact. The general guide download, the GitHub wrapper and manually recompressed folders are not accepted by the publisher.
3. Open PowerShell in that directory. To check and extract locally before publishing, run the optional offline check below. Supply the digest from the trusted record. The publisher verifies the layout and manifest, extracts expected files into a new directory, and hashes the extracted files. It executes no archived code.

```powershell
Set-Location -LiteralPath 'C:\Ops\Incoming'
$zip = '.\rke2-windows-transfer.zip'
$approved = (Read-Host 'Approved ZIP SHA-256 from the release record').Trim()
.\Publish-WindowsTransfer.ps1 -PackagePath $zip -ExpectedSha256 $approved -VerifyOnly
if ($LASTEXITCODE -ne 0) { throw 'Stop. The laptop could not verify this release.' }
```

For the briefing variant, substitute `rke2-windows-transfer-briefing.zip` wherever the laptop sets `$zip`. Confirm the reported revision matches your record. A verification failure stops the handoff. The next step repeats verification even if you skip this offline check.

### 4. Publish to JFrog from the laptop

Replace the example URL, repository key and folder. Use the service address, typically ending in `/artifactory`. Enter paths relative to that service. Do not use the browser UI address. This block is independent of the optional offline check.

```powershell
Set-Location -LiteralPath 'C:\Ops\Incoming'
$zip = '.\rke2-windows-transfer.zip'
$target = @{
    ArtifactoryUrl = 'https://jfrog.example.invalid/artifactory'
    Repository = 'generic-local'
    Folder = 'team/windows-server'
}
.\Publish-WindowsTransfer.ps1 @target -PackagePath $zip
if ($LASTEXITCODE -ne 0) { throw 'Stop. Publication did not finish successfully.' }
```

Enter the separately approved digest. Read the proposed host and path before confirming. Use the hidden token prompt for the scoped laptop credential. The default is Bearer authentication. For a reference token, see [authentication and recovery](TRANSFER.md#authentication-and-recovery). Keep credentials out of command history, URLs and configuration files.

After local verification, the publisher checks existing objects, [uploads](https://docs.jfrog.com/artifactory/reference/deployartifact) the **original verified ZIP** and `SHA256SUMS.txt` with a checksum header, and reads both back to compare the bytes. It skips matching objects and refuses conflicting content. The extracted folder stays on the laptop.

**Release checkpoint.** Require exit code `0` and **Publication verified**. Record the printed ZIP URL. The default example produces the following two objects. Replace `<digest>` with the complete lowercase ZIP hash.

- `generic-local/team/windows-server/<digest>/rke2-windows-transfer.zip`
- `generic-local/team/windows-server/<digest>/SHA256SUMS.txt`

Give the jump-server operator the service URL, repository, folder, variant and verified ZIP URL. The operator obtains the expected digest independently. Keep the laptop's upload token on the laptop.

### 5. Retrieve and verify the kit on the jump server

Open a fresh PowerShell console in the folder containing the separately approved publisher. Set the **same target values** as the laptop. Use a read-only token. Add `-Briefing` after `-Receive` if the release includes the presentation.

```powershell
Set-Location -LiteralPath 'C:\Ops\Incoming'
$target = @{
    ArtifactoryUrl = 'https://jfrog.example.invalid/artifactory'
    Repository = 'generic-local'
    Folder = 'team/windows-server'
}
$stage = Join-Path $HOME ('rke2-' + [guid]::NewGuid().ToString('N'))
.\Publish-WindowsTransfer.ps1 @target -Receive -Destination $stage
if ($LASTEXITCODE -ne 0) { throw 'Stop. The jump server could not verify the release.' }
$kit = Join-Path $stage 'rke2-windows'
Set-Location -LiteralPath $kit
Get-Content .\SOURCE.txt
```

Enter the approved digest at the prompt. Confirm the target and supply the read-only credential. The script uses GET requests, checks the published checksum and ZIP, verifies every expected file and extracts into the new directory. The destination must be new, with an existing local parent. Compare the source and variant in `SOURCE.txt` with the approved record. Expect **Download verified and extracted**. Nothing has been deployed to RKE2.

Keep this console open and the `scripts` folder intact. If you reconnect, return to the printed **Kit folder** and recreate the deployment variables below. Keep settings, logs, credentials and VM media outside the verified folder.

### 6. Configure the jump server and VM media

The kit contains the **deployment tools and templates**. The VM media is a separate input. The publisher accepts only the project transfer ZIP. Use your approved media intake process to stage the following files in JFrog.

| Choice | Stage in JFrog | Configure in the external JSON |
|---|---|---|
| Fresh ISO | [Download and verify Windows Server and VirtIO](#get-the-installation-media). Use licensed media for production. Mirror both ISOs in an approved repository. | Set `WindowsArtifact` and `VirtioArtifact` to repository-relative paths. Set `WindowsSha256` and `VirtioSha256` to the approved hashes of the two ISO files. |
| OVA | Export one powered-off VM with one supported, self-contained VMDK. Keep a tested rollback copy. | Set the selected `ImportProfiles` entry's `Artifact` to the OVA path and `Sha256` to the hash of that OVA. |
| OVF | Upload the OVF descriptor and its VMDK into the same JFrog folder. Preserve the exact sibling filename in the descriptor. | Set `Artifact` and `Sha256` for the OVF and `DiskSha256` for its referenced VMDK. |

Use Python 3.9+, `kubectl.exe` and a matching `virtctl.exe` on the jump server, plus a local VNC viewer. These examples assume the clients are on `PATH`. For a restricted host, use [approved tools from Artifactory](WINDOWS-JUMP.md#use-tools-from-artifactory). Give the deployment identity read access to the selected media, metadata and tool paths. A token for the transfer folder alone might not cover them.

```powershell
$config = Join-Path $HOME 'jump-server.json'
if (!(Test-Path -LiteralPath $config)) {
    Copy-Item -LiteralPath .\examples\jump-server.example.json -Destination $config
}
notepad.exe $config
```

Edit the copy. Set `ArtifactoryUrl` to the **media service** and `AuthMode` to the approved mode. For example, a Windows artifact value might be `generic-local/windows/Windows Server 2025.iso`. Paths are raw repository keys and filenames without the service URL. Save the JSON and close the editor. Do not use the deployment ZIP digest as a media hash. Empty media hash fields request Artifactory metadata. Approved pins keep planning and deployment on the intended version.

**For an import**, install an approved QEMU distribution and point `QemuImgExe` to `qemu-img.exe` if it is not on `PATH`. Edit `ws01-ova` or `ws02-ovf` in the example. Match the source firmware and target disk controller. Set `BootDriverReady` to the JSON boolean `true` only after verifying Windows can boot with that controller. QEMU converts the disk format without installing Windows drivers. Allow private cache space for the export, VMDK and QCOW2. Review [supported export formats](WINDOWS-JUMP.md#import-from-artifactory) before proceeding.

### 7. Set the target and check readiness

Start with a clean deployment environment. Remove unintended overrides such as `IMPORT_PROFILE` on an ISO run or a stale `ISO_ROOT`. Use the approved kubeconfig in both VNC terminals. Change the example context and `YOUR_CLASS`. Use only the permissions assigned to the deployment identity.

```powershell
$env:KUBECONFIG = "$HOME\.kube\config"
$context = 'rke2-lab'
kubectl config get-contexts
kubectl --context $context version
kubectl --context $context get storageclass
virtctl --context $context version
```

Stop if the target is wrong or cannot be reached. Confirm capacity with the platform team. The default ISO VM requests two vCPUs, 8 GiB of guest RAM, an 80 GiB OS disk and at least 14 GiB of installer volumes. Reserve extra space for scratch volumes, storage overhead and replication. For imports, allocate at least the full virtual disk capacity rounded up to GiB, regardless of compressed file size.

Set `$source` to `'iso'` or `'import'`. For OVF use the configured OVF profile in place of `ws01-ova`. Set the target names and sizes once. Keep the same `$vm` values for testing, planning and deployment. The following examples assume an existing namespace.

```powershell
$source = 'iso'
$vm = @{
    Source = $source
    ConfigPath = $config
    KubeContext = $context
    StorageClass = 'YOUR_CLASS'
    VMName = 'ws01'
    Namespace = 'winlab'
    Cpu = 2
    Memory = 8
    DiskSize = 80
}
if ($source -eq 'import') {
    $vm.ImportProfile = 'ws01-ova'
    $vm.Namespace = 'winimport'
    $vm.VMName = 'ws-import'
    $vm.DiskSize = 120
}
```

If the namespace does not exist and you are authorized to create it, run `$vm.CreateNamespace = $true` now. Preflight checks creation rights. Only deployment creates the missing namespace.

Run the standalone check for the selected source. Use the media repository credential when prompted. Choose a new report path for each run.

```powershell
$check = Join-Path $HOME ("preflight-{0}.json" -f [guid]::NewGuid())
.\scripts\Test-WindowsPreflight.ps1 @vm -ReportPath $check
if ($LASTEXITCODE -ne 0) { throw "Stop. Inspect $check before continuing." }
```

The explicit `Source` value limits the check to your selected route. To test both options separately from this deployment, see [Check both options](WINDOWS-JUMP.md#check-both-options).

The standalone check validates the selected source, Windows tools, JFrog access, RKE2 permissions, KVM, KubeVirt, CDI, upload route and storage. Add `-StageTools` for configured, pinned tool downloads or `-VerifyMedia` for full media staging and conversion. Inspect warnings, particularly limits on what the identity could verify. See [check results and exit codes](WINDOWS-JUMP.md#read-the-results).

### 8. Review the plan and start deployment

Run the plan first. It may download media and use the local cache. For imports it converts the VMDK to QCOW2 and verifies the guest disk content. It makes no cluster changes.

```powershell
.\scripts\Deploy-Windows.ps1 @vm -Operation Plan
```

| Check the plan | Fresh installation | Import |
|---|---|---|
| Disk layout | Two DVD DataVolumes and one blank OS DataVolume | One OS DataVolume backed by the converted disk |
| Boot and networking | Windows installer first, then the OS disk. Pod networking enabled. | Existing OS disk first. No guest network interface. |
| Before approval | Match namespace, VM, CPU, RAM, storage class and size to the request. | Also confirm firmware, disk bus, rollback copy and source isolation plan. |

**The next command changes the cluster.** If the plan is wrong, correct the configuration and repeat the checks. For an approved plan, run the following in the original console. If the release, configuration or media changes, repeat validation and planning first. Use the credential for the media repository if prompted. Confirm the exact target at the deployment prompt.

```powershell
$report = Join-Path $HOME ("preflight-deploy-{0}.json" -f [guid]::NewGuid())
.\scripts\Deploy-Windows.ps1 @vm -Operation Deploy -ReportPath $report
```

`Deploy` always repeats mandatory preflight with the actual files and target. A failed or incomplete check or an inability to save a required validation report stops the script before cluster changes. Warnings permit deployment and require review. After confirmation, the script prepares storage, requests a paused VM start and uploads the media through CDI. Keep the printed console commands and protect both JSON reports. A passing report does not confirm a successful upload or Windows boot.

**GitHub Actions option.** To deploy through an approved runner instead of this interactive command, configure the [Windows runner](WINDOWS-JUMP.md#optional-windows-github-actions-runner) and use the [deployment workflow](AUTOMATION.md#run-the-workflow) for the same reviewed release. The runner checks out repository code and uses its own configuration and permissions. It does not automatically run the folder extracted in step 5. Both deployment workflows publish [`preflight.json` under Artifacts](AUTOMATION.md#find-the-validation-report) on successful and failed `preflight` and `deploy` runs. They request seven days of retention. Direct PowerShell runs use the local report paths above.

### 9. Open the console and verify the guest

1. In a second PowerShell window, set `$env:KUBECONFIG` to the same file used above. Run the VNC proxy command printed by `Deploy`. Keep it running. The printed command identifies the resolved client, context, namespace and VM.
2. Connect a VNC viewer on the jump server to `127.0.0.1`, port `5901`. A paused VM may show a blank screen. In the original console run the printed unpause command if prompted. For a fresh installation immediately press Space inside VNC at the initial DVD prompt.
3. Follow only the steps for [a VMware import](#verify-an-ovf-or-ova-import) or [a fresh ISO installation](#finish-a-fresh-iso-installation). Then [record the result](#record-the-deployment).

### Verify an OVF or OVA import

**Skip Windows Setup and `Finalize`.** Sign in locally while the guest NIC is absent. Check the applications, data, disk layout and time. Restart the guest and repeat sign-in. Keep the original isolated and the rollback copy intact. Follow the [import cutover instructions](IMPORT.md#connect-the-guest-and-cut-over) only after approval.

### Finish a fresh ISO installation

Choose the correct Windows edition and Desktop Experience if wanted. Load `viostor\2k25\amd64` for Server 2025 or `viostor\2k22\amd64` for Server 2022 from the VirtIO DVD. Select the blank OS disk matching the requested size. Ignore later DVD prompts. Install the VirtIO drivers and QEMU guest agent, check networking and activation, and shut down from inside Windows. See [Windows Setup](#choose-the-edition-and-driver) for details.

In the original PowerShell session, confirm the VM has stopped before detaching the DVDs. Use the same cluster context and VM identity. `Finalize` checks the managed VM and original disk and starts it again.

```powershell
if ($vm.Source -ne 'iso') { throw 'Finalize is for ISO installations only.' }
kubectl --context $vm.KubeContext -n $vm.Namespace wait `
    --for='jsonpath={.status.printableStatus}=Stopped' "vm/$($vm.VMName)" --timeout=10m
if ($LASTEXITCODE -ne 0) { throw 'Confirm Windows is shut down before finalizing.' }
.\scripts\Deploy-Windows.ps1 -Operation Finalize -Source iso -ConfigPath $config `
    -KubeContext $vm.KubeContext -Namespace $vm.Namespace -VMName $vm.VMName
```

Reconnect VNC after the restart. Run the proxy again if the prior session ended. Verify Windows reaches sign-in with the DVDs detached and settings intact. Preserve the OS volume. Do not apply the manual disk-only manifest to a script-managed VM.

### Record the deployment

Retain the source revision, approved ZIP hash, JFrog release URL, validation reports, target context, namespace, VM name and boot result in the approved system. The deployment procedure ends here. Continue with [operations](#operate-and-recover-the-vm) as needed.

## Recover a corporate deployment

| Where it stopped | What to do |
|---|---|
| Build or transfer verification | Check the selected commit, required files and variant. Confirm the independently recorded hash belongs to the original inner ZIP. Reject changed or unexpected content and obtain a fresh approved copy. |
| Local extraction | Use a new destination under a private, writable local folder. Never deploy from a partial directory. The next attempt must repeat verification. |
| JFrog upload or download | Confirm the HTTPS service address, CA trust and permissions. Check the exact repository, folder, ZIP hash and `-Briefing` selection. Retry a partial upload with the same approved ZIP. An object mismatch requires repository-owner review. |
| Media or preflight | Check the external JSON, per-file hashes, metadata access, tool versions, cache, target, KVM, CDI and storage. Correct the failure and use a new report filename. |
| Interrupted deployment | Inspect the original VM, DataVolumes, PVCs and events before retrying. Use the [same identity and verified media](AUTOMATION.md#retry-safely). Do not delete the OS disk or create a second VM to clear a conflict. |
| Guest boot or cutover | Keep an imported VM disconnected. Check firmware and boot drivers against the export. Follow [migration recovery](IMPORT.md) or [installation troubleshooting](#troubleshooting) before further changes. |

For an interrupted deployment, run these read-only checks in the jump-server session with the original `$vm` values. Check the VM, its volumes and the most recent events. Use your platform team's help if the identity cannot list these resources.

```powershell
kubectl --context $vm.KubeContext -n $vm.Namespace get vm $vm.VMName -o wide
kubectl --context $vm.KubeContext -n $vm.Namespace get vmi,dv,pvc -o wide
kubectl --context $vm.KubeContext -n $vm.Namespace get events --sort-by=.metadata.creationTimestamp
```

**Manual path below.** The remaining setup and installation sections are reference material for administrators and for a direct installation from macOS or Linux. Skip the manual provisioning steps for a VM already created by the scripts.

## Check the cluster

### Connect from your workstation

Use two terminals in the extracted folder. Use Bash or Zsh and the same kubeconfig in both. Commands run on the workstation unless marked **RKE2 server**, **worker** or **Windows**. Stop if a command fails or identifies the wrong cluster.

If you already have working cluster access, keep it. Otherwise, an administrator can use these paths in an authorized shell on an **RKE2 server**.

```bash
export PATH="/var/lib/rancher/rke2/bin:$PATH"
export KUBECONFIG=/etc/rancher/rke2/rke2.yaml
kubectl get nodes
```

For remote access, request a scoped kubeconfig or download it through Rancher. If authorized to use a copy of the [RKE2 admin kubeconfig](https://docs.rke2.io/cluster_access), store it separately, restrict it to your account with `chmod 600` and replace the **copy's** `127.0.0.1` API address with a reachable server name covered by its certificate. Keep TLS validation enabled. Set `KUBECONFIG` to that file in each terminal. Keep credentials outside this folder.

Install [kubectl](https://kubernetes.io/docs/tasks/tools/) within [one minor version of the API server](https://kubernetes.io/releases/version-skew-policy/), `curl`, either `shasum` or `sha256sum`, and a VNC viewer such as [TigerVNC](https://tigervnc.org/) or `remote-viewer`. You can use an Apple Silicon Mac as the client. The guest will run on an AMD64 worker.

```bash
kubectl config current-context
kubectl version
kubectl get nodes -o wide -L kubernetes.io/arch,kubernetes.io/os
kubectl get storageclass
kubectl get crd kubevirts.kubevirt.io cdis.cdi.kubevirt.io
kubectl get namespace winlab
```

**Read the results.** Use the server's Kubernetes minor version. At least one Linux AMD64 node must be Ready and schedulable. `NotFound` is expected for the two CRDs on a new cluster and for the new `winlab` namespace. `Forbidden` means the check was inconclusive. If `winlab` exists, inspect its contents and ownership before proceeding. Use a dedicated empty namespace and change every namespace reference consistently if you rename it.

### Verify the worker

On each candidate **Linux worker**, check the host devices and CPU. The optional `virt-host-validate` utility comes with libvirt client tools on many distributions.

```bash
uname -m
grep -m1 -E '(^| )(vmx|svm)( |$)' /proc/cpuinfo
grep -m1 '^flags' /proc/cpuinfo | tr ' ' '\n' | grep -E '^(sse4_2|popcnt)$'
ls -l /dev/kvm /dev/net/tun /dev/vhost-net
sudo virt-host-validate qemu
```

Look for `x86_64`, Intel VT-x (`vmx`) or AMD-V (`svm`), and usable KVM. If these nodes are VMs, the **outer hypervisor** must expose nested virtualization and the required CPU features. Server 2025 needs SSE4.2 and POPCNT exposed to the guest. Resolve KVM failures before starting. An IOMMU warning about device passthrough alone does not prevent this example. See [KubeVirt host validation](https://kubevirt.io/user-guide/cluster_admin/installation/) and [Windows Server hardware requirements](https://learn.microsoft.com/en-us/windows-server/get-started/hardware-requirements?pivots=windows-server-2025).

Allow two schedulable CPUs, 8 GiB for Windows **plus** memory for QEMU, launcher overhead, the operating system and cluster workloads. Inspect node **Allocated resources** with `kubectl describe node NODE_NAME`. A node with only 8 GiB total cannot fit this example.

### Check storage and policy

- **Storage.** Select a dynamic [StorageClass](https://kubernetes.io/docs/concepts/storage/storage-classes/) that provisions `ReadWriteOnce` (RWO) claims in `Filesystem` mode, allows regular disk image files and is accessible from an eligible worker. This guide does not assume a default class. If the list is empty, install or request a storage provisioner first. For replicated storage such as Longhorn, check replica health, placement and actual free capacity.
- **Capacity.** The DVs request 94 GiB total. Budget up to another 14 GiB for concurrent [CDI scratch claims](https://github.com/kubevirt/containerized-data-importer/blob/v1.67.0/doc/scratch-space.md), plus filesystem overhead, provider rounding, replication and snapshots. Check quota for PVC count and requested bytes. Both uploads may reserve scratch space before either file transfers. Leave at least 12 GiB free on the client for the example downloads.
- **Placement.** Prefer shared, node-accessible storage for resilience. With node-local storage use `WaitForFirstConsumer` so the scheduler can place volumes on the same eligible node. Local storage ties recovery to that node. Avoid local `Immediate` provisioning across multiple nodes.
- **Admission.** [RKE2's CIS profile](https://docs.rke2.io/security/pod_security_standards) can enforce restricted Pod Security. The pinned KubeVirt manifest labels its operator namespace privileged. Have the platform owner review that namespace, CDI, the launcher requirements and your workload policy before proceeding. Keep any approved exceptions narrowly scoped. Do not disable security controls cluster-wide.
- **Connectivity.** The client needs Microsoft, Fedora and GitHub download access or approved mirrors. Workers need the operator and workload images, normally from `quay.io`. Policies must allow the API server to reach webhooks and aggregated APIs, and the upload proxy to reach CDI upload pods. The guest needs working DNS, time and allowed outbound access for evaluation activation and updates.

## Choose your versions

This example pins [KubeVirt v1.10.0](https://github.com/kubevirt/kubevirt/releases/tag/v1.10.0), `virtctl` v1.10.0 and [CDI v1.67.0](https://github.com/kubevirt/containerized-data-importer/releases/tag/v1.67.0). The [KubeVirt 1.10 release notes](https://kubevirt.io/user-guide/release_notes/#v1100) cover Kubernetes **1.35, 1.36 and 1.37**. Check your vendor’s support policy for your specific RKE2, storage and network combination.

| What you found | Next action |
|---|---|
| Both operators are healthy | Keep them. Use the installed KubeVirt version for `virtctl`. Skip installation. |
| Neither CRD exists, server is 1.35–1.37 | Review the pinned release files and install the add-ons below. |
| An operator is missing, managed or unhealthy | Identify the owner, check existing CRs and events, and install only the missing component through the appropriate management path. |
| Another Kubernetes minor version | Consult the [support matrix](https://github.com/kubevirt/sig-release/blob/main/releases/k8s-support-matrix.md), release notes and supported CDI release. Use matching files. Avoid upgrading an existing cluster just to follow the example. |

For an existing installation, inspect versions and find the real upload proxy namespace.

```bash
kubectl get kubevirts.kubevirt.io -A \
  -o custom-columns='NAMESPACE:.metadata.namespace,NAME:.metadata.name,VERSION:.status.observedKubeVirtVersion,PHASE:.status.phase'
kubectl get cdis.cdi.kubevirt.io \
  -o custom-columns='NAME:.metadata.name,VERSION:.status.observedVersion,PHASE:.status.phase'
kubectl get svc -A | grep cdi-uploadproxy
```

For the pinned example, [fetch-tools.sh](scripts/fetch-tools.sh) downloads the workstation binary and four YAML files into `./tools`. It checks SHA-256 values against the pinned GitHub release asset digests before installing the files. It does not contact Kubernetes. Run it once, then set the path in **both terminals**.

```bash
bash scripts/fetch-tools.sh
export PATH="$PWD/tools:$PATH"
virtctl version --client
```

For a different version, use the corresponding [KubeVirt release assets](https://github.com/kubevirt/kubevirt/releases) and [virtctl installation guide](https://kubevirt.io/user-guide/user_workloads/virtctl_client_tool/). Match the **workstation** platform, for example `darwin-arm64` or `linux-amd64`. Verify the asset digest and install it as `virtctl` on your path. Check the selected release's command flags. Use the matching operator and CR downloads if installing new add-ons.

## Install the add-ons

**Cluster administrator, new install only.** Complete [version selection and the tool download](#choose-your-versions) first. These upstream manifests install cluster-wide APIs, RBAC and controllers. Review the four downloaded files and current context. For a Rancher, Helm, GitOps or platform-managed deployment, follow its existing lifecycle and skip resources it manages. Do not force ownership conflicts.

### Install CDI

```bash
kubectl apply --server-side -f tools/cdi-operator.yaml
kubectl wait --for=condition=Established crd/cdis.cdi.kubevirt.io --timeout=3m
kubectl -n cdi rollout status deployment/cdi-operator --timeout=5m
kubectl apply --server-side -f tools/cdi-cr.yaml
kubectl wait --for=condition=Available cdis.cdi.kubevirt.io/cdi --timeout=15m
```

### Install KubeVirt

Use server-side apply for the large operator CRD to avoid the client-side annotation size limit. The second file tells the operator to deploy the control plane and node handlers.

```bash
kubectl apply --server-side -f tools/kubevirt-operator.yaml
kubectl wait --for=condition=Established crd/kubevirts.kubevirt.io --timeout=3m
kubectl -n kubevirt rollout status deployment/virt-operator --timeout=5m
kubectl apply --server-side -f tools/kubevirt-cr.yaml
kubectl -n kubevirt wait --for=condition=Available \
  kubevirts.kubevirt.io/kubevirt --timeout=15m
```

### Verify both services

For custom deployments, substitute their actual namespaces. A fresh reconciliation can take several minutes.

```bash
kubectl -n kubevirt get pods
kubectl -n cdi get pods
kubectl -n cdi get svc cdi-uploadproxy
kubectl get nodes -l kubevirt.io/schedulable=true \
  -o custom-columns='NODE:.metadata.name,ARCH:.status.nodeInfo.architecture,KVM:.status.allocatable.devices\.kubevirt\.io/kvm'
virtctl version
```

Look for healthy `virt-api`, `virt-controller`, `virt-handler`, CDI controller, API server and upload proxy pods. At least one eligible AMD64 worker should advertise nonzero KVM capacity. That count is a scheduling resource. Check available CPU and RAM separately. Check [upstream installation](https://kubevirt.io/user-guide/cluster_admin/installation/) and [CDI setup](https://kubevirt.io/user-guide/storage/containerized_data_importer/) if these checks fail.

If you came from the quick start, resume at [Get both ISOs](QUICKSTART.md#2-get-both-isos).

## Get the installation media

**Migrating an existing VM?** Return to [OVF and OVA import](IMPORT.md) after checking the cluster. You may need the VirtIO driver ISO below for conversion. Skip the Windows installer and blank disk.

### Windows Server ISO

1. Choose [Windows Server 2025 Evaluation](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2025) or [Windows Server 2022 Evaluation](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2022). Complete Microsoft's registration if requested. For a licensed deployment, obtain the edition and installation media through your organization's Microsoft licensing channel.
2. In the row for your language, choose the **ISO download, 64-bit edition**. Skip the VHD and optional language/features media. A VHD is an existing disk image and follows a different process.
3. Save the complete file as `windows.iso` beside this guide. Leave the ISO intact. If your browser saved a long filename, move and rename that file. Check that the extension appears only once.

**Optional command-line download.** After completing the applicable Microsoft steps, use **one** of these English (US) links instead of the browser download. Each writes `windows.iso`. If a redirect changes or returns HTML, copy the new ISO link from the Microsoft page.

**2025** — about 7.59 GiB at verification.

```bash
curl -fL --proto '=https' --proto-redir '=https' --retry 3 \
  'https://aka.ms/WinServ2025iso-enus' -o windows.iso
```

**2022** — about 4.70 GiB at verification.

```bash
curl -fL --proto '=https' --proto-redir '=https' --retry 3 \
  'https://go.microsoft.com/fwlink/p/?LinkID=2195280&clcid=0x409&culture=en-us&country=US' \
  -o windows.iso
```

Microsoft lists a **180-day evaluation** for both releases and requires online activation **within the first 10 days** to avoid automatic shutdown. Plan for activation and eventual replacement before using evaluation media. Keep license keys out of manifests, terminal history and screenshots.

### VirtIO driver ISO

Windows Setup needs a storage driver to see the virtual disk. This [VirtIO project](https://github.com/virtio-win/virtio-win-pkg-scripts#downloads) build contains both server versions, the network driver and guest agent installer. The versioned [Fedora-hosted ISO](https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/archive-virtio/virtio-win-0.1.302-1/virtio-win-0.1.302.iso) keeps the paths reproducible.

```bash
base=https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/archive-virtio
curl -fL --proto '=https' --proto-redir '=https' --retry 3 \
  "$base/virtio-win-0.1.302-1/virtio-win-0.1.302.iso" -o virtio-win.iso
```

The project distinguishes community and WHQL-certified drivers. Use approved signed drivers for the guest and your security policy. Use vendor-certified media if required. Never turn off Windows driver signature enforcement to work around a failed load.

### Check the files

```bash
ls -lh windows.iso virtio-win.iso
file windows.iso virtio-win.iso
if command -v shasum >/dev/null; then
  shasum -a 256 windows.iso virtio-win.iso
else
  sha256sum windows.iso virtio-win.iso
fi
```

Expect ISO 9660 or UDF optical media. The example VirtIO file is 877,373,440 bytes. Windows builds and languages vary. Reject web pages, interrupted downloads and unexpected file types. Compare SHA-256 values with the publisher's trusted digest for the exact edition, language and build when provided. A locally calculated hash only records the bytes you received. An RPM checksum cannot validate an ISO.

## Create the disks and VM

**Terminal A.** Inspect [volumes.yaml](manifests/volumes.yaml), [vm-install.yaml](manifests/vm-install.yaml) and [vm-installed.yaml](manifests/vm-installed.yaml). Keep any customization to CPU, memory, firmware, labels or networking identical across the two VM files. Apply the VM files **one at a time**. They describe different stages of the same machine.

The example uses Q35, BIOS, no virtual TPM, a VirtIO disk, two [SATA CD-ROMs](https://kubevirt.io/user-guide/storage/disks_and_volumes/#cdrom), and a VirtIO NIC on the pod network. [Manual run strategy](https://kubevirt.io/user-guide/compute/run_strategies/) keeps Windows shut down while you detach the DVDs. Decide before installing whether your environment requires [UEFI, Secure Boot and SMM](https://kubevirt.io/user-guide/compute/virtual_hardware/#biosuefi) or [persistent TPM and UEFI state](https://kubevirt.io/user-guide/compute/persistent_tpm_and_uefi_state/). Those configurations need separate validation and backup planning. Switching boot modes after installation can leave the disk unbootable.

### Set the storage class

Set `SC` to the exact class name from `kubectl get storageclass`. Check its provisioner, binding mode and reclaim policy. If your ISO exceeds its target, enlarge the corresponding request **before** creation. With `spec.storage` CDI can increase the PVC request to account for filesystem overhead.

```bash
SC='YOUR_CLASS'
kubectl get storageclass "$SC" -o yaml
kubectl create namespace winlab
```

If a platform administrator already created the namespace, confirm it is empty and approved for VM use before skipping creation. The following are useful spot checks. Also ensure you can read and update VMs, use the start, unpause, stop and VNC subresources, and inspect PVCs and events. See [KubeVirt authorization](https://kubevirt.io/user-guide/cluster_admin/authorization/).

```bash
kubectl -n winlab auth can-i create virtualmachines.kubevirt.io
kubectl -n winlab auth can-i create datavolumes.cdi.kubevirt.io
kubectl -n winlab auth can-i create uploadtokenrequests.upload.cdi.kubevirt.io
kubectl -n cdi auth can-i create pods --subresource=portforward
kubectl -n winlab get vm,dv,pvc
```

**Stop if you find existing disks or a VM with these names.** Use the server-side dry runs to catch API, validation and admission failures before creating storage. Some storage and scheduling problems appear only after creation.

```bash
kubectl get storageclass "$SC" &&
sed "s/STORAGE_CLASS/$SC/g" manifests/volumes.yaml |
  kubectl create --dry-run=server -f -
kubectl apply --dry-run=server -f manifests/vm-install.yaml
```

### Start paused for the first boot

```bash
kubectl get storageclass "$SC" &&
sed "s/STORAGE_CLASS/$SC/g" manifests/volumes.yaml | kubectl create -f - &&
kubectl apply -f manifests/vm-install.yaml &&
virtctl -n winlab start ws01 --paused
```

The start request lets KubeVirt schedule a consumer for [delayed binding](https://github.com/kubevirt/kubevirt/blob/v1.10.0/docs/localstorage-disks.md). With `WaitForFirstConsumer`, pending claims can be normal before this step. With `Immediate`, provisioning may have already started. Avoid forcing separate uploads to bind independently across local disks or zones. The VM waits for the media to populate and then pauses before firmware boot.

```bash
kubectl -n winlab get dv,pvc,pods -o wide
kubectl -n winlab wait --for='jsonpath={.status.phase}=UploadReady' \
  dv/windows-iso dv/virtio-iso --timeout=15m
```

**Checkpoint.** Both ISO DataVolumes should show `UploadReady`. The blank OS volume should be progressing to `Succeeded`. Wait for the two upload targets here. Waiting for all three volumes to finish before sending the ISOs would block the installation.

## Upload both ISOs

### Open the temporary proxy

In **Terminal B**, confirm you are using the same cluster. Leave this foreground process running and check that it reports `Forwarding from 127.0.0.1:18443`. If that port is busy, select another free port and change both upload URLs.

```bash
kubectl config current-context
kubectl -n cdi port-forward --address=127.0.0.1 svc/cdi-uploadproxy 18443:443
```

The default CDI certificate typically names an internal service. The lab commands below use `--insecure` **only** for that confirmed loopback tunnel on a trusted workstation. This skips checking the proxy's TLS identity. The Kubernetes API connection still uses your kubeconfig. For a shared workstation or production upload, use an approved HTTPS endpoint with a matching DNS name and trusted CA, replace the URL and **omit** `--insecure`. See [CDI certificates and uploads](https://kubevirt.io/user-guide/storage/containerized_data_importer/).

### Send the files

In **Terminal A**, run each upload separately. `--no-create` targets the existing DV. Keep your computer awake and maintain network access. A slow link or large ISO can take several minutes. Wait for processing to complete.

```bash
virtctl -n winlab image-upload dv windows-iso --no-create \
  --image-path=windows.iso --uploadproxy-url=https://127.0.0.1:18443 --insecure
```

```bash
virtctl -n winlab image-upload dv virtio-iso --no-create \
  --image-path=virtio-win.iso --uploadproxy-url=https://127.0.0.1:18443 --insecure
```

```bash
kubectl -n winlab wait --for='jsonpath={.status.phase}=Succeeded' \
  dv/windows-iso dv/virtio-iso dv/ws01-os --timeout=15m
kubectl -n winlab get dv,pvc
kubectl -n winlab wait --for='jsonpath={.status.printableStatus}=Paused' \
  vm/ws01 --timeout=15m
kubectl -n winlab get vm,vmi -o wide
```

**Checkpoint.** All DVs have succeeded, the PVCs are bound, and the VM reports `Paused`. The VMI may show `Running` with a paused condition. Stop the upload proxy with **Ctrl+C** in B. A paused guest is intentionally waiting for you.

## Install Windows

### Open the display before unpausing

In **Terminal B**, run a loopback [VNC proxy](https://kubevirt.io/user-guide/user_workloads/accessing_virtual_machines/#accessing-the-graphical-console-vnc). Open your viewer while the command runs. Use host `127.0.0.1`, TCP port `5901`. TigerVNC accepts `127.0.0.1::5901` for an explicit port. A blank display is normal until you unpause.

```bash
virtctl -n winlab vnc ws01 --proxy-only --port=5901
```

Alternatively, if `remote-viewer` is installed, use `virtctl -n winlab vnc ws01` to launch it directly. Use one viewer at a time. The serial console cannot display the Windows installer. If VNC disconnects, reopen it without restarting the VM.

In **Terminal A**, unpause. Immediately focus the viewer and press **Space** when the boot-from-DVD prompt appears. You can tap Space as the firmware starts. Some media begin Setup automatically.

```bash
virtctl -n winlab unpause vm ws01
```

### Choose the edition and driver

1. Select language, regional format and keyboard. Choose **Install Windows Server** or **Install now**. For Server 2025, acknowledge the clean-install warning only after confirming this is the new VM with the blank OS disk.
2. Choose **Windows Server Standard (Desktop Experience)** or the matching Evaluation entry. Choose Datacenter if that is your intended edition. Editions without the Desktop Experience suffix install [Server Core](https://learn.microsoft.com/en-us/windows-server/get-started/install-options-server-core-desktop-experience). Changing that choice later requires a clean install.
3. Accept the applicable terms. Choose **Custom** if prompted for the installation type. At disk selection, it is normal to see no storage yet.
4. Select **Load driver → Browse**. Expand the **VirtIO** DVD. Its drive letter can vary. Select the matching folder below, leave incompatible drivers hidden, and load the compatible Red Hat VirtIO storage driver. Use **Next** or **Install** as shown.
5. Check the disk size and identity. Select the **single ~80 GiB unallocated disk**, then continue. Let Setup create the required partitions. **Stop** if you see unexpected data, extra writable disks or an unfamiliar size.
6. Let Windows restart as needed. **Press a key for DVD boot only on the very first boot.** On every later restart, allow the prompt to time out so the installed disk boots.

| Device | Server 2025 | Server 2022 |
|---|---|---|
| VirtIO block disk in this VM | `viostor\2k25\amd64` | `viostor\2k22\amd64` |
| Network adapter | `NetKVM\2k25\amd64` | `NetKVM\2k22\amd64` |
| Serial channel for the guest agent | `vioserial\2k25\amd64` | `vioserial\2k22\amd64` |
| Only for a customized VirtIO **SCSI** disk | `vioscsi\2k25\amd64` | `vioscsi\2k22\amd64` |

The driver follows the **OS disk bus**, regardless of the DVD bus. The supplied VM uses `disk.bus: virtio`, so start with **viostor**. See the [KubeVirt driver guide](https://kubevirt.io/user-guide/user_workloads/windows_virtio_drivers/) and [Microsoft installation steps](https://learn.microsoft.com/en-us/windows-server/get-started/install-windows-server).

### Finish the guest setup

1. Set a strong unique local Administrator password and store it securely. Use the VNC viewer's **Send Ctrl+Alt+Del** action to sign in.
2. In File Explorer open the VirtIO DVD. Run **`virtio-win-gt-x64.msi`** as an administrator and install the drivers, including NetKVM and VirtIO Serial. Then install **`guest-agent\qemu-ga-x86_64.msi`** if the QEMU Guest Agent is not already installed. Accept approved publisher prompts and reboot if requested.
3. Check Device Manager. For a missing Ethernet controller, select **Update driver → Browse my computer** and select the NetKVM directory above. Use the serial driver if the agent cannot communicate. Leave IPv4 on DHCP for [masquerade networking](https://kubevirt.io/user-guide/network/interfaces_and_networks/#masquerade).
4. Set the correct time zone. Run Windows Update, reboot as needed and verify activation. The VM resource name `ws01` does not automatically rename Windows. If desired, rename the computer before joining a domain.

In **Windows PowerShell**, verify the boot disk, network, DNS and guest agent. Use an approved internal DNS test name instead of Microsoft if outbound internet access is restricted.

```powershell
Get-Disk | Select-Object Number, FriendlyName, Size, IsBoot
Get-NetIPConfiguration
Resolve-DnsName www.microsoft.com
Get-Service -DisplayName '*QEMU*'
cscript.exe "$env:SystemRoot\System32\slmgr.vbs" /xpr
```

Expect a boot disk near 80 GiB, a DHCP address with gateway and DNS servers, and the QEMU Guest Agent service running. If evaluation activation is pending, check the clock, DNS, proxy and outbound policy, then use **Settings → System → Activation**. Confirm activation again after Windows Update.

## Switch to disk-only boot

In **Windows**, finish any pending updates and select **Shut down**. A restart keeps the current VMI alive. In **Terminal A**, wait until the VM is stopped before applying the second manifest. Keep the OS volume.

```bash
kubectl -n winlab wait --for='jsonpath={.status.printableStatus}=Stopped' \
  vm/ws01 --timeout=10m &&
kubectl apply -f manifests/vm-installed.yaml &&
virtctl -n winlab start ws01
```

The new configuration removes both CD-ROMs and their volume references. The same `ws01-os` disk is now first in boot order. The ISO DVs still exist separately for recovery.

```bash
kubectl -n winlab wait --for=condition=Ready vm/ws01 --timeout=10m
kubectl -n winlab get vm,vmi,pvc -o wide
kubectl -n winlab get vmi ws01 \
  -o jsonpath='{range .spec.volumes[*]}{.name}{" => "}{.dataVolume.name}{"\n"}{end}'
kubectl -n winlab wait --for=condition=AgentConnected vmi/ws01 --timeout=5m
virtctl -n winlab guestosinfo ws01
```

**Acceptance checks**

- The VM reports `Running` and the VMI lists `os => ws01-os` with neither ISO attached. The OS PVC remains `Bound`.
- Reopen `virtctl -n winlab vnc ws01 --proxy-only --port=5901` and reconnect the viewer. This boot was **not paused**. Windows should reach the sign-in screen with your previous settings and no DVD prompt.
- Sign in. Confirm the expected edition, activation state and networking. The [guest agent](https://kubevirt.io/user-guide/user_workloads/guest_agent_information/) should report OS details once its service starts. If only the agent check fails, inspect that service and the serial driver in Windows.

## Connect over RDP

This optional method uses a temporary [virtctl port forward](https://github.com/kubevirt/kubevirt/blob/v1.10.0/pkg/virtctl/portforward/portforward.go). VNC remains available for recovery.

1. **Check network exposure first.** The example forwards TCP 3389 from the pod interface to the guest. Once RDP is enabled, other workloads able to reach that pod IP may also reach the port. Review [NetworkPolicy](https://kubevirt.io/user-guide/network/networkpolicy/) enforcement, Windows Firewall scope and access to the KubeVirt port-forward subresource. The local tunnel limits the listener on your workstation only.
2. In **Windows**, open **Server Manager → Local Server → Remote Desktop**. Allow remote connections, leave Network Level Authentication enabled, and authorize only the intended users. Verify the Remote Desktop firewall rules for the active network profile. See [Microsoft's RDP guidance](https://learn.microsoft.com/en-us/windows-server/remote/remote-desktop-services/remotepc/remote-desktop-allow-access).
3. From the **workstation**, keep the following process running.

```bash
virtctl -n winlab port-forward --address=127.0.0.1 vm/ws01 13389:3389
```

In Windows App or another RDP client, connect to **`127.0.0.1:13389`**. Use `.\Administrator` or an authorized Windows account. Verify the server identity if a certificate prompt appears, especially because the tunnel uses a loopback address. End the tunnel with **Ctrl+C**. No NodePort, LoadBalancer or public firewall opening is needed.

The address inside Windows is behind network address translation. It can differ from the VMI's pod IP and is normally unreachable directly from your laptop. A guest that needs its own LAN address, inbound application services or domain-specific DNS needs a separate network design.

## Operate and recover the VM

### Routine power operations

These examples use the manual VM `winlab/ws01` and the current context. For a jump-server deployment, specify the same `--context`, namespace and VM name you used to deploy. For imported guests, keep the network disconnected until cutover.

Check the VM state first. Issue only the command for the intended operation. After the initial install, start normally without `--paused`.

| Task | Workstation command |
|---|---|
| View state and node placement | `kubectl -n winlab get vm,vmi -o wide` |
| Start a stopped VM | `virtctl -n winlab start ws01` |
| Request a graceful stop | `virtctl -n winlab stop ws01` |
| Restart a running VM | `virtctl -n winlab restart ws01` |
| Reconnect to the viewer | `virtctl -n winlab vnc ws01 --proxy-only --port=5901` |
| Check guest details | `virtctl -n winlab guestosinfo ws01` |

Prefer shutting down inside Windows for planned maintenance. The example allows 180 seconds for termination. A forced power-off can corrupt pending writes. With `Manual`, budget for an operator to start the guest again after an outage. Plan node drains as downtime for this RWO example. Check [live migration requirements](https://kubevirt.io/user-guide/compute/live_migration/) before promising failover or changing storage.

### Backup and restore

1. Keep the installed VM definition, storage settings, media versions and driver hashes with your deployment records. Save any edits separately from the original example. Keep credentials in an approved secret store.
2. Back up the **contents** of `ws01-os` as well as the VM configuration. An RKE2 etcd backup contains cluster metadata and does not by itself capture the virtual disk data. Use a VM-aware backup system or a tested storage backup and a separate failure domain.
3. If using [KubeVirt snapshots](https://kubevirt.io/user-guide/storage/snapshot_restore_api/), verify the snapshot APIs, controller, CSI driver and matching VolumeSnapshotClass. Start with a clean shutdown. For live backups, test Windows application consistency and guest-agent integration. Retain an independent backup.
4. Restore into an isolated test environment with a distinct VM and restored PVC. Confirm sign-in, file integrity and application health before relying on the backup. Avoid bringing two copies of a domain-joined guest onto the same network.

### Remove only the installation media

**Manual ISO installations only.** These commands refer to the manual manifests. For an automated installation, use the [PowerShell finalization step](#finish-a-fresh-iso-installation) and retain the original managed definition for recovery. Do not apply the manual manifest or deletion commands to a script-managed VM.

After the cold-boot test and a backup, inspect the active references and the persistent claims. Confirm no other VM uses the ISO volumes.

```bash
kubectl -n winlab get vm ws01 -o jsonpath='{.spec.template.spec.volumes}{"\n"}'
kubectl -n winlab get dv,pvc
```

If you want to reclaim the space and the only reference is `ws01-os`, the following deletes the two media DVs and normally their backing claims. It is optional. Keep the local ISOs for repair or driver updates.

```bash
kubectl -n winlab delete dv windows-iso virtio-iso
```

> **Protect the OS disk.** Deleting `dv/ws01-os`, its PVC or the entire `winlab` namespace can permanently erase Windows. Check the PV reclaim policy before deleting storage. The separate OS DV in this guide is independent of the VM. Deleting just a stopped VM leaves its separately created disks in place.

To recover the VM definition after accidental removal, first verify that the original `ws01-os` DV and bound PVC still exist and are unused. Reapply `manifests/vm-installed.yaml` and start `ws01`. **Never create a new blank disk as a substitute for a missing OS volume.** Restore missing data from backup. To reattach retained DVDs for repair, shut the guest down, verify both ISO DVs are present, reapply the installation VM file, and use the paused console procedure. Choose Windows repair tools instead of reinstalling.

## Troubleshooting

For a jump-server deployment, start with [the recovery checks](#recover-a-corporate-deployment) and use the actual resource names. The commands below use the manual example.

Start by finding the **first** failing resource. A pending disk can prevent a launcher pod from ever starting. Check actual events before retrying creation.

```bash
kubectl -n winlab get vm,vmi,dv,pvc,pods -o wide
kubectl -n winlab describe vm ws01
kubectl -n winlab describe dv windows-iso
kubectl -n winlab get events --sort-by=.metadata.creationTimestamp
kubectl -n kubevirt get pods -o wide
kubectl -n cdi get pods -o wide
```

For a specific failing pod, use `kubectl -n winlab describe pod POD_NAME` and `kubectl -n winlab logs POD_NAME --all-containers --tail=100`. Replace `POD_NAME` and the namespace with the actual values. Inspect the affected DV or PVC by name. Redact credentials, tokens and private addresses before sharing diagnostics.

| Symptom | What to check or change |
|---|---|
| `no matches for kind` or unavailable webhook | Verify the context, CRDs and operator conditions. Wait for the relevant API server and webhook endpoints. Check control-plane connectivity, DNS and policies. |
| `annotations: Too long` applying the operator | Use `kubectl apply --server-side` for the pinned release. Investigate field ownership conflicts before changing managed resources. |
| `Forbidden`, Pod Security violation or a crashing handler | Identify the rejecting controller and namespace in events. Check RBAC, RKE2 CIS policy, AppArmor and SELinux denials. Correct the specific policy through the platform owner. |
| No schedulable nodes or `Insufficient devices.kubevirt.io/kvm` | Check AMD64, virtualization flags, nested virtualization, `/dev/kvm`, handler logs, taints, available CPU and memory. Verify that the node with storage is eligible. |
| `WaitForFirstConsumer` or `PendingPopulation` persists | Confirm you issued the paused start and all three DV names match. Inspect provisioning pod events, topology, CSI health and quotas. Avoid force-binding separate local volumes to different nodes. |
| Scratch PVC pending or upload never ready | Check `kubectl get cdiconfig config -o yaml`, scratch class, RWO filesystem support, space and PVC count. For custom raw block configurations check [device ownership](https://github.com/kubevirt/containerized-data-importer/blob/v1.67.0/doc/block_cri_ownership_config.md) and the version-specific [RKE2 containerd options](https://docs.rke2.io/reference/linux_agent_config#containerd). |
| Upload certificate error, connection refused or large transfer drops | Verify the proxy namespace, active port forward and loopback port. For a remote proxy check CA, DNS name, request-size limits and timeouts. After a disconnect inspect DV phase. Retry only the missing file once it returns to `UploadReady`. Leave `Succeeded` volumes alone. |
| VNC black screen, WebSocket failure or missed prompt | Check `Paused`, unpause once, then focus VNC. Confirm VNC permission and WebSocket support through any Rancher proxy. If the blank disk has not begun installation, stop the VM, wait for `Stopped` and repeat the paused start and VNC steps. |
| No bootable device or Setup repeats | Check that `windows-iso` actually contains the Microsoft DVD, both uploads succeeded, and the correct stage manifest is active. On installation reboots let the DVD prompt expire. After installation check the original firmware mode and OS disk reference. |
| No disk appears in Setup | Check that the driver DVD is attached as SATA. Load `viostor` for the supplied VirtIO disk and select the correct `2k25` or `2k22` AMD64 subdirectory. Check driver signing and the OS DV status. |
| Windows opens a console instead of a desktop | You may have selected Server Core. Back up anything needed and plan a clean installation of Desktop Experience if the GUI is required. |
| No network, agent or RDP | Check NetKVM, VirtIO Serial, QEMU Guest Agent service and DHCP. Test DNS and time. For RDP, check Windows Firewall, NLA, permissions, local port conflicts and `Get-NetTCPConnection -LocalPort 3389 -State Listen` in Windows. |
| VM will not mount after moving nodes | Look for PVC node affinity or an RWO multi-attach error. Confirm the original instance is off and storage detached before reattachment. Protect the disk from concurrent writes. |

If you escalate, include the RKE2 server version, operator versions, storage class and binding mode, DV phases, VM conditions and recent events. Preserve the existing OS claim while investigating.
