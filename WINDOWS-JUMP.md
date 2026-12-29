# Deploy from a Windows jump server

Run [Deploy-Windows.ps1](scripts/Deploy-Windows.ps1) on the Windows jump server. Choose a fresh ISO install or an OVF/OVA import from JFrog. Keep the full `scripts` folder together, including [JumpServer.Common.ps1](scripts/JumpServer.Common.ps1), [deploy.py](scripts/deploy.py) and [prepare_import.py](scripts/prepare_import.py). Windows runs on a Linux KVM worker in RKE2.

## First run

For a cross-zone handoff, [verify the transfer ZIP and extracted files](TRANSFER.md) before running the deployment scripts. Use the verified folder in place of the example path below.

1. Extract the deployment ZIP to a short local path such as `C:\Ops\rke2-windows`. Open a normal Windows PowerShell 5.1 or PowerShell 7 console. Use an account authorized to run the reviewed scripts. If your organization requires signing, follow its signing process.
2. Check that the jump host can reach Artifactory over trusted HTTPS. For cluster changes, it also needs the Kubernetes API, a scoped kubeconfig, and working KubeVirt, CDI and storage. See [RKE2 prerequisites](README.md#check-the-cluster).
3. Have Python 3.9+, `kubectl.exe` and `virtctl.exe` available or configure [approved mirrored tools](#use-tools-from-artifactory) below. No Python packages, Bash, WSL or JFrog CLI are needed. For a server with no installed tools, start with `Fetch`.
4. Copy the [example configuration](examples/jump-server.example.json) to your profile. Edit the copy and keep it out of Git. Configure the service URL and either the ISO paths or the [import profiles](#import-from-artifactory) before running the script.

```powershell
Set-Location C:\Ops\rke2-windows
$config = Join-Path $HOME 'jump-server.json'
if (!(Test-Path -LiteralPath $config)) {
    Copy-Item .\examples\jump-server.example.json $config
}
notepad.exe $config
```

Copy once. If your profile already contains `jump-server.json`, edit the existing copy. Close the editor after saving. Verify the hostname before supplying a token.

## Automatic checks on Deploy

Select `Deploy` as usual. The script checks the chosen source, Windows host, available cache space and tools, prepares and verifies the requested media, then checks the live cluster with the actual VM settings. Any `FAIL` stops deployment before the first cluster change. Review `WARN` entries separately. A previous report cannot authorize a new run.

When you select a JFrog source, deployment verifies current read access even if the cache already contains a pinned copy. Keep the trusted repository available. Deployment can stage configured tools with approved pins. Use local ISO paths and installed tools if your ISO deployment must avoid JFrog.

To retain the report locally, supply a new filename. This example **deploys** after successful checks and interactive confirmation. Change the settings to match your environment. To test without deployment, use the next section.

```powershell
$report = Join-Path $HOME ("preflight-deploy-{0:yyyyMMdd-HHmmss}.json" -f (Get-Date))
.\scripts\Deploy-Windows.ps1 -Operation Deploy -Source iso `
    -ConfigPath "$HOME\jump-server.json" -VMName win-app-01 `
    -KubeContext rke2-lab -StorageClass longhorn -ReportPath $report
```

For an import use `-Source import -ImportProfile ws01-ova` instead and set `-DiskSize` to cover the full virtual capacity. GitHub Actions supplies a unique report path automatically for both sources. See [the report download instructions](AUTOMATION.md#find-the-validation-report).

## Run the preflight

Run [Test-WindowsPreflight.ps1](scripts/Test-WindowsPreflight.ps1) under the account that will deploy. It checks the configured JFrog files and the selected RKE2 context. It leaves cluster resources unchanged. A separate Windows runner account needs its own check.

### Check both options

Open a new console in the extracted folder. Replace the sample context, class, VM name and sizing. Use the intended deployment name so the script can detect conflicts. The example checks an 80 GiB disk for each option. For imports, use at least the source disk's full virtual capacity.

```powershell
Set-Location C:\Ops\rke2-windows
$check = @{
    ConfigPath   = "$HOME\jump-server.json"
    KubeContext  = 'rke2-lab'
    StorageClass = 'longhorn'
    VMName       = 'win-app-01'
    Cpu          = 2
    Memory       = 8
    DiskSize     = 80
}
$report = Join-Path $HOME ("preflight-{0:yyyyMMdd-HHmmss}.json" -f (Get-Date))
.\scripts\Test-WindowsPreflight.ps1 @check -Source both -ReportPath $report
$LASTEXITCODE
```

The script prompts for a missing StorageClass and requests a JFrog token through a hidden prompt when needed. Review the host before entering a credential. For unattended use, pass `-NonInteractive` and supply `JFROG_ACCESS_TOKEN` through an approved secret store. An interactive caller can also supply a SecureString through `-AccessToken`. Use the [authentication settings](#set-the-artifactory-paths) from the deployment JSON.

By default, `both` checks the ISO pair and every configured import profile. Remove unused sample profiles. A named `-ImportProfile` or `IMPORT_PROFILE` narrows the import check to one export. Clear that environment variable for ISO-only runs. The checks compare alternative deployments independently, without reserving capacity for two simultaneous VMs.

### Check one option or validate the full media

```powershell
.\scripts\Test-WindowsPreflight.ps1 @check -Source iso
.\scripts\Test-WindowsPreflight.ps1 @check -Source import -ImportProfile ws01-ova
```

For a full check of one approved export, add `-VerifyMedia`. This can transfer many gigabytes and write sensitive VM data to the private cache. Run it with a specific profile first. For a fresh install, use `-Source iso -VerifyMedia` instead.

```powershell
.\scripts\Test-WindowsPreflight.ps1 @check -Source import -ImportProfile ws02-ovf -VerifyMedia
```

| Option | What it does |
|---|---|
| Default check | Verifies direct HTTPS read access to each selected JFrog file. Checks SHA-256 pins or repository metadata, compares the checksum header when available and hashes existing cached files. Closes large responses after the headers. Reads and verifies an OVF descriptor up to 4 MiB to identify its one adjacent VMDK. |
| `-VerifyMedia` | Calls the existing local `Plan` after host and media checks pass. Downloads missing media, verifies full hashes, checks ISO/UDF signatures or runs the import validator and QEMU conversion, checks the virtual size and builds the VM definition. Reuses verified cache entries. With `both`, allows space for all selected plans and can stage every profile. |
| `-StageTools` | Downloads missing Python, kubectl and virtctl files only when configured with approved SHA-256 pins. Runs the verified tools from the cache or temporary extraction. The default check expects configured tool files to be cached. Install QEMU separately for imports. |
| `-WindowsIso` and `-VirtioIso` | Check local ISO files instead of their corresponding JFrog artifacts. Supplying both local paths with `-Source iso` and no JSON uses installed tools. |
| `-Kubeconfig` and `-KubeContext` | Use a specific kubeconfig file and context. Otherwise the script uses the normal kubeconfig lookup and current context. Verify the target, especially on a shared jump host. |
| `-IsoNamespace` and `-ImportNamespace` | Defaults are `winlab` and `winimport`. Use `-Namespace` or `VM_NAMESPACE` to set a common target. The source-specific switches take precedence. `-CreateNamespace` only checks permission to create a missing namespace. Rerun after it exists. |
| `-CdiNamespace` and `-UploadProxyUrl` | Use a custom CDI namespace instead of `cdi` or check a trusted external HTTPS upload endpoint instead of the loopback tunnel. |
| `-TimeoutSeconds` | Sets the timeout for each cluster client invocation and JFrog response headers, default 15 seconds. Full downloads and conversion follow the deployment helper's own timeouts. |
| `-ReportPath` | Creates a new UTF-8 JSON file in an existing directory. Choose a new filename for each run. Protect the report because it can identify cluster resources and profile names. |

Keep the entire `scripts` folder together. [JumpServer.Common.ps1](scripts/JumpServer.Common.ps1) shares configuration, credentials and tool handling with deployment. [Preflight-Media.ps1](scripts/Preflight-Media.ps1) checks the media and [preflight_cluster.py](scripts/preflight_cluster.py) checks the cluster. Python 3.9 or later uses only the standard library. A failure to locate these files, Python or configured clients can prevent some checks.

### Read the results

- **PASS** means the indicated check succeeded. Exit code `0` allows warnings by default.
- **WARN** identifies a condition requiring review, such as restricted operator visibility, a separate VNC operator, or inadequate scratch headroom. Add `-FailOnWarning` for exit code `2` when warnings are the only issues.
- **FAIL** means a required check failed or could not run. The exit code is `1`. Correct failures before deployment. A report write error also returns `1`. The script never overwrites an existing report.

```powershell
$result = Get-Content -LiteralPath $report -Raw | ConvertFrom-Json
$result.checks | Where-Object { $_.status -ne 'PASS' } |
    Format-Table scope, check, status, message -Wrap
```

| Area | What to investigate |
|---|---|
| Jump host and JFrog | Check script execution, Python, the cache write probe and free space, proxy trust, token mode and file permissions. For an uncached ISO, OVA or VMDK, the default check cannot verify every byte. Use `Plan` or `-VerifyMedia`. A cache estimate excludes filesystem overhead. A mounted drive or share may need a separate capacity check. |
| Import | Confirm the selected firmware, boot controller, `BootDriverReady` attestation and QEMU format support. Windows driver readiness is an operator assertion. Use the [migration checklist](IMPORT.md#prepare-the-source) to confirm the source, application shutdown and backup. |
| RKE2 and KubeVirt | Verify context and client versions, served APIs, operator availability, eligible Ready Linux amd64 workers, hardware virtualization and allocatable CPU and memory. Allocatable resources describe node capacity before existing pod usage. |
| CDI | Verify DataVolume and upload APIs, CDI status and [upload proxy](https://kubevirt.io/user-guide/storage/containerized_data_importer/) health. The default probe creates a temporary kubectl port-forward bound to `127.0.0.1` and closes it after `/healthz`. The local tunnel relies on the authenticated Kubernetes API. External URLs use certificate validation. |
| Access and names | Check namespace state, deployment permissions, VNC and unpause rights, and conflicts with the requested VM, VMI, DataVolumes or PVCs. [Authorization reviews](https://kubernetes.io/docs/reference/access-authn-authz/authorization/#checking-api-access) test the current identity without creating resources. If names already exist, inspect ownership and the [retry guide](AUTOMATION.md#retry-safely) before continuing. |
| Storage | Check the provisioner, binding mode, CDI StorageProfile, ReadWriteOnce filesystem support, scratch class, namespace quotas and PVC LimitRanges. The default ISO plan requests 94 GiB plus up to 14 GiB scratch before overhead. A single-disk import can need another disk's worth of scratch. Confirm real backend space, CSI health, topology and replication overhead with the storage team. |

Use the [access checklist](AUTOMATION.md#access-checklist) for the deployment identity. Some optional checks require visibility into nodes, operators, storage profiles, namespaces, quotas or limit ranges. Ask a platform administrator to verify any restricted checks. Avoid granting broad privileges just to clear a warning.

The script creates the cache directory if necessary and removes its write probe, temporary descriptor, input file and temporary Python runtime. Staged tools and verified media remain in the cache. It never uploads a disk or creates a PVC, DataVolume, namespace or VM. A nonproduction deployment is still needed to confirm admission, scheduling, storage provisioning, actual uploads, Windows boot, VNC access, licensing and recovery.


## Choose the deployment source

After editing your trusted JSON, run a plan. Choose **1** for a fresh ISO installation or **2** to import an existing VMware VM from Artifactory. You can also type `iso` or `import`. Supply `-Source iso` or `-Source import` to bypass the menu. Non-interactive runs default to ISO for compatibility.

```powershell
.\scripts\Deploy-Windows.ps1 -Operation Plan -ConfigPath "$HOME\jump-server.json"
```

| Choice | What the script prepares | After Deploy |
|---|---|---|
| `1` · `iso` | Windows and VirtIO DVDs, a blank system disk and a VM | Complete Windows Setup over VNC. Shut down and run `Finalize`. |
| `2` · `import` | One verified Windows boot disk from an OVA or OVF and a VM with no guest NIC | Unpause over VNC. Verify local sign-in and a second boot before network cutover. Skip `Finalize`. |

Both paths prompt for missing VM name, namespace, StorageClass, CPU, memory and disk size. **Plan** prepares local files and prints Kubernetes objects without calling the cluster. **Deploy** validates the selected media and cluster, then provisions and starts the VM paused after interactive confirmation. **Fetch** only stages files. With `-NonInteractive`, supply required settings in advance and review a plan before authorizing deployment.

## Import from Artifactory

1. Review [source preparation and rollback](IMPORT.md#prepare-the-source). Use an approved powered-off VMware export. Confirm the Windows boot driver for the target controller is already active. QEMU changes disk format but cannot install missing drivers.
2. Install an approved Windows build of [QEMU](https://www.qemu.org/download/#windows) with `qemu-img.exe` and its dependent libraries. If the host can only reach JFrog, use your mirrored QEMU distribution. Use a trusted PATH or set `QemuImgExe` to the absolute executable path.
3. Add `ImportProfiles` to your existing JSON outside the checkout. The [example configuration](examples/jump-server.example.json) includes both formats. Replace the placeholders and remove unused profiles. Leave `BootDriverReady` false until you verify the boot driver, then change it to the JSON boolean `true`. Fetch works before this check.
4. Use a private, access-controlled cache with space for the original download, extracted VMDK and converted QCOW2. Allow for full-size temporary files. A short path such as `D:\VMCache` helps avoid Windows path length limitations. Treat these files as sensitive server data.

Merge the following settings into your configuration as needed. The profile points to a specific export under your existing Artifactory URL. For OVF, store its VMDK next to the descriptor under the exact filename referenced by the XML.

```json
{
  "QemuImgExe": "C:\\Program Files\\qemu\\qemu-img.exe",
  "ImportProfiles": {
    "ws01-ova": {
      "Artifact": "vm-exports-local/ws01/v1/ws01.ova",
      "Sha256": "",
      "Firmware": "uefi",
      "DiskBus": "virtio",
      "BootDriverReady": false
    },
    "ws02-ovf": {
      "Artifact": "vm-exports-local/ws02/v1/ws02.ovf",
      "Sha256": "",
      "DiskSha256": "",
      "Firmware": "bios",
      "DiskBus": "sata",
      "BootDriverReady": false
    }
  }
}
```

- **Integrity** — `Sha256` pins the OVA or OVF. For a separate VMDK, `DiskSha256` pins that file. An empty value requests SHA-256 from Artifactory metadata via `/api/storage`. Use approved pins to keep Plan and Deploy on an identical release. The helper verifies an embedded OVA manifest when present. Publisher certificates require separate verification.
- **Firmware** — Match `bios`, `uefi` without Secure Boot or `secure-uefi` with Secure Boot and SMM. The profile supplies the hardware settings. The script does not infer them from the OVF.
- **Controller** — `virtio` requires `viostor`, `scsi` requires `vioscsi` and `sata` requires an active SATA AHCI boot driver. If unsure, use [virt-v2v to prepare Windows](IMPORT.md#convert-a-vmware-export).
- **Supported exports** — One VM with one self-contained, unencrypted `streamOptimized` or `monolithicSparse` VMDK. Supply a flat, uncompressed OVA tar with one UTF-8 OVF and one VMDK, optionally one `.mf` and `.cert`, or an OVF with a sibling VMDK. Preserve the filename in the OVF and VMDK extent. For multiple disks, split disks, extra files, driver injection or TPM dependencies, follow the [manual migration guide](IMPORT.md).

### Preview and deploy an import

The script selects a sole profile automatically. With several profiles, enter one at the prompt or set `-ImportProfile`. This example uses the `ws01-ova` profile. Replace the example context and StorageClass.

```powershell
$import = @{
    ConfigPath    = "$HOME\jump-server.json"
    Source        = 'import'
    ImportProfile = 'ws01-ova'
    VMName        = 'ws-import'
    Namespace     = 'winimport'
    StorageClass  = 'longhorn'
    KubeContext   = 'rke2-lab'
    Cpu           = 4
    Memory        = 12
    DiskSize      = 100
}
.\scripts\Deploy-Windows.ps1 -Operation Plan @import
```

Expect one upload DataVolume named `ws-import-os`, one boot disk, `autoattachPodInterface: false` and no installer. The disk size must cover the full virtual capacity rounded up to GiB. Plan runs [the conversion helper](scripts/prepare_import.py), checks the QCOW2 and compares guest disk contents with the VMDK. It caches verified results under `converted` by VMDK digest. Deployment rechecks the file.

```powershell
.\scripts\Deploy-Windows.ps1 -Operation Deploy -CreateNamespace @import
```

Omit `-CreateNamespace` for an existing namespace. Use the printed VNC and unpause commands to [validate the first boot](IMPORT.md#test-the-first-boot). Check local sign-in, application data and a second boot before [network cutover](IMPORT.md#connect-the-guest-and-cut-over). Adjust `winimport/ws-import` in the examples if you used different names. Retry interrupted uploads with identical settings. A stopped, fully provisioned import requires a manual start.

## Fresh ISO installation

### Download and preview

```powershell
.\scripts\Deploy-Windows.ps1 -Operation Fetch -Source iso -ConfigPath $config
.\scripts\Deploy-Windows.ps1 -Operation Plan -Source iso -ConfigPath $config
```

**Fetch** downloads or verifies both DVDs and any configured tool artifacts. **Plan** validates the media, prompts for VM settings and prints the four Kubernetes objects. Both phases leave the cluster untouched. Without pinned ISO checksums, each invocation checks Artifactory for the current file digests and may ask for a token again. A plan with fully verified, pinned cached files can run offline.

### Create the guest

Use the same settings as the preview. If the namespace already exists, omit `-CreateNamespace`. The default context comes from your current kubeconfig. You can set it explicitly with `-KubeContext`.

```powershell
$env:KUBECONFIG = "$HOME\.kube\config"
.\scripts\Deploy-Windows.ps1 -Operation Deploy -Source iso -ConfigPath $config -CreateNamespace
```

The script prompts for any missing VM name, namespace, StorageClass, CPU, RAM and disk size, then asks you to confirm the target. It stages two ISO volumes and one blank OS disk, starts the VM paused, uploads the media and prints the VNC and unpause commands.

1. Run the printed VNC proxy command in the first PowerShell window. If you used a custom kubeconfig, set `$env:KUBECONFIG` in both windows. The printed commands use the resolved `virtctl.exe` path on Windows.
2. Connect an approved VNC viewer on the jump server to host `127.0.0.1`, TCP port `5901`. TigerVNC accepts `127.0.0.1::5901`.
3. Run the printed unpause command in another window and immediately press Space inside VNC at the DVD prompt.
4. Follow [Windows Setup](README.md#install-windows). Load `viostor\2k25\amd64` for Server 2025 or `viostor\2k22\amd64` for Server 2022. Select the blank disk matching the size you requested. Let later DVD prompts time out.
5. Install the VirtIO drivers and QEMU guest agent. Confirm Windows reaches sign-in and has working networking. **Shut down from Windows** before finalization.

### Finalize the Windows installation

In the original console, use the same VM name, namespace and context. Finalize checks the stopped VM and original disk identity, detaches the two DVDs, and starts Windows. It needs no ISO files. It can still use cached client tools from the config.

```powershell
.\scripts\Deploy-Windows.ps1 -Operation Finalize -ConfigPath $config
```

Reconnect VNC to check sign-in. The original OS disk stays attached and the two installation volumes remain available for recovery. Use the [automation guide](AUTOMATION.md) for retry behavior.

## Set the Artifactory paths

The [JFrog download endpoint](https://docs.jfrog.com/artifactory/reference/retrieveartifact) joins a service URL, repository key and path. For example, to retrieve `https://jfrog.corp.example/artifactory/iso-local/server/Windows%20Server%202025.iso`, use these settings.

```json
{
  "ArtifactoryUrl": "https://jfrog.corp.example/artifactory",
  "AuthMode": "Bearer",
  "WindowsArtifact": "iso-local/server/Windows Server 2025.iso",
  "VirtioArtifact": "iso-local/drivers/virtio-win-0.1.302.iso",
  "CacheDirectory": "D:\\KubeVirt\\Cache"
}
```

Use plain spaces inside repository paths. The script encodes the segments. Leave out the browser UI prefix, query strings, signed URLs, leading slashes and `/api/storage`. The two files can live in different repositories on the same Artifactory service. The example host and paths are placeholders. No server address or credentials were supplied with this guide.

- **Bearer** — the default. Use a read-only [JFrog access token](https://docs.jfrog.com/administration/docs/access-tokens). The token prompt is hidden.
- **Basic** — set `AuthMode` to `Basic` and `Username` to the token owner's username for a reference token that requires basic authentication.
- **Anonymous** — use only for an approved repository with anonymous read access.

Pass a PowerShell SecureString via `-AccessToken` or supply the `JFROG_ACCESS_TOKEN` environment secret for unattended runs. Keep the token out of JSON, URLs, command history and the repository. The script removes this environment variable while running the deployment helper, then restores the caller's environment.

The default cache is `%LOCALAPPDATA%\KubeVirtJump`. Choose a private, access-controlled NTFS directory with capacity for both multi-GB ISOs, tool files and temporary downloads. Files stream to a unique partial file, are checked with SHA-256 and then moved into a digest-specific directory. A cache hit is rehashed. If a transfer fails, rerun it. Partial files are discarded.

To pin media, set `WindowsSha256` and `VirtioSha256` to trusted 64-character hex digests. If blank, the script requests `checksums.sha256` from the [Artifactory storage API](https://docs.jfrog.com/artifactory/reference/getstorageitem). This checks consistency with the repository. An independently approved digest adds a separate trust check. HTTPS certificate validation stays enabled. The script requests a [direct Artifactory transfer](https://docs.jfrog.com/installation/docs/step-4-control-your-signed-url-downloads) and rejects redirects to keep authorization on the configured host.

## Use tools from Artifactory

You can run without public internet access on the jump host. Use existing tools or add the following pairs to the same JSON file. **Every tool download requires its own independently approved SHA-256 pin.** Leave both fields blank for a preinstalled tool. When configured, the script verifies and uses that tool for the current invocation.

| Configuration fields | Approved file to mirror for an x64 jump host |
|---|---|
| `PythonArtifact` and `PythonSha256` | Official [Windows x64 Python embeddable ZIP](https://docs.python.org/3/using/windows.html#the-embeddable-package), 3.9 or newer, with `python.exe` at its root. The script extracts it into a private temporary directory and removes it after use. |
| `KubectlArtifact` and `KubectlSha256` | Windows AMD64 [kubectl.exe](https://kubernetes.io/docs/tasks/tools/install-kubectl-windows/) compatible with your RKE2 API server. |
| `VirtctlArtifact` and `VirtctlSha256` | Windows AMD64 client matching the installed KubeVirt version. For the [pinned example](https://github.com/kubevirt/kubevirt/releases/tag/v1.10.0) the release asset is `virtctl-v1.10.0-windows-amd64.exe`. |

Example repository paths are `tools-local/kubernetes/v1.36.0/kubectl.exe` and `tools-local/kubevirt/v1.10.0/virtctl-v1.10.0-windows-amd64.exe`. Use your actual versions. The script temporarily prepends verified client directories to its PATH. To select an existing interpreter directly, use `-PythonExe 'C:\Python312\python.exe'`.

The cluster still needs access to its configured container registries. Mirroring the Windows ISOs does not mirror KubeVirt or CDI container images.

## Repeatable PowerShell options

Run `Get-Help .\scripts\Deploy-Windows.ps1 -Full` for parameters. For ISO without a JSON file, the script prompts for missing Artifactory settings, or accepts `-ArtifactoryUrl`, `-WindowsArtifact` and `-VirtioArtifact`. Use `-WindowsIso` and `-VirtioIso` for local paths if the files are already staged. A local path overrides the corresponding repository path.

For repeatable settings, use a PowerShell hashtable. Replace the sample cluster context and storage class. Add `-NonInteractive` only when you intend to skip the confirmation and have supplied all required settings.

```powershell
$vm = @{
    Source       = 'iso'
    ConfigPath   = "$HOME\jump-server.json"
    KubeContext  = 'rke2-lab'
    Namespace    = 'winlab'
    VMName       = 'win-app-01'
    StorageClass = 'longhorn'
    Cpu          = 4
    Memory       = '12Gi'
    DiskSize     = '120Gi'
}
.\scripts\Deploy-Windows.ps1 -Operation Plan @vm
```

Change `Plan` to `Deploy` when ready. Then run `Finalize` after shutdown. The VM settings also support the [deployment environment variables](AUTOMATION.md#configure-the-deployment). The Artifactory URL fallback is `JFROG_URL`. Prefer an explicit vetted URL in your config. Use `-CdiNamespace` for a custom upload proxy namespace or `-UploadProxyUrl` for an approved HTTPS endpoint.

## Optional Windows GitHub Actions runner

The [Windows workflow](.github/workflows/deploy-windows-jump.yml) runs either source on the jump server. The [general workflow](.github/workflows/deploy-windows.yml) also calls this job for imports. Keep both workflow files and the entire `scripts` directory in the packaged paths on the default branch.

1. Register an isolated, trusted runner with labels `self-hosted`, `windows` and `kubevirt`. Configure the service account with a scoped kubeconfig and [required permissions](AUTOMATION.md#access-checklist). Confirm it can access the API and Artifactory, trust internal certificates, run the tools and write to the cache. Its profile may differ from yours.
2. Configure the `kubevirt-windows` GitHub environment. Restrict deployments to the trusted default branch and use reviewers as appropriate. Keep credentials outside the checkout. Create the target namespaces before dispatch.
3. In **Actions → Windows Server on KubeVirt via Windows jump host → Run workflow**, choose `iso` or `import`, then `preflight` to check the Windows runner. Leave `import_profile` empty for ISO. For imports, enter an approved name such as `ws01-ova`. A single configured profile can be selected automatically. Inspect warnings and resolve failed checks. Run `plan` and review the VM name, sizing, class and logged plan. Run `deploy` with identical settings.
4. Connect from an authorized workstation. For ISO, finish Setup, shut down and dispatch `finalize` with `iso`. For import, validate Windows offline and follow the [network cutover procedure](IMPORT.md#connect-the-guest-and-cut-over). The job ends at the VNC handoff. It never connects the imported guest to the network automatically.

The separate `preflight` operation performs a lightweight check only. Stage any configured pinned tools under the service account before that check. The `deploy` operation runs its own mandatory checks, even if you skip the separate dispatch. Both operations [publish a JSON report](AUTOMATION.md#find-the-validation-report) on success and failure. Imports use this Windows job from either workflow.

| Environment setting | Type | Purpose |
|---|---|---|
| `JUMP_CONFIG_PATH` | Variable | Required absolute path outside the checkout, e.g. `C:\Ops\Config\jump-server.json`. Restrict write access to trusted admins. |
| `KUBEVIRT_CONTEXT` | Variable | Required cluster context for preflight, deployment and finalization. |
| `KUBEVIRT_NAMESPACE` | Variable | Optional ISO namespace, default `winlab`. |
| `KUBEVIRT_IMPORT_NAMESPACE` | Variable | Optional import namespace, default `winimport`. |
| `KUBEVIRT_WAIT_SECONDS` | Variable | Optional timeout per wait or transfer. Defaults to 7200 for imports and 1800 for ISO. The Windows job limit is 360 minutes. |
| `JFROG_ACCESS_TOKEN` | Secret | Read-only access unless anonymous downloads are approved. Never put a token or URL in `import_profile`. |

The [reusable workflow](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows) receives only the named JFrog secret from the general workflow. A Windows environment secret of the same name takes precedence.

## Resolve common problems

| Symptom | Check |
|---|---|
| HTTP 401, 403 or 404 | Verify the service URL, repository key, exact filename, token mode and read rights. If metadata is unavailable, use approved SHA-256 pins. |
| Redirect, TLS or connection error | Confirm direct download support, proxy rules and the jump host's trusted CA chain. Use your organization's certificate process. |
| SHA-256 mismatch | Stop and compare approved media and repository digests. Inspect and quarantine any damaged cached copy before retrying. |
| Python or client unavailable | Configure the matching tool pairs or use installed tools on the caller's PATH. Run in a standard console for interactive prompts. |
| Import blocked before planning | Confirm the profile name, Windows boot driver, QEMU executable and full virtual disk size. Use the manual guide if the export contains several disks. |
| Runner succeeds but VNC command fails elsewhere | Use that workstation's local `virtctl.exe` path, kubeconfig and equivalent cluster context. The runner's cache path may be private to its service account. |

Run `.\tests\Test-JumpServer.ps1` and `.\tests\Test-Preflight.ps1` with installed Python for offline checks. The [hosted validation workflow](AUTOMATION.md#set-up-github-actions) runs these tests on Windows with simulated JFrog responses and synthetic media. Run `preflight` again on the corporate runner to check its actual Artifactory access, cluster permissions and storage. Verify guest boot separately.
