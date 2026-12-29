# Automate Windows Server deployment

Choose `iso` for a new installation or `import` to migrate an existing Windows disk. The [Python entry point](scripts/deploy.py) and [PowerShell launcher](scripts/Deploy-Windows.ps1) prompt for the source. Both GitHub Actions deployment workflows have a `source` dropdown. A terminal with no source setting prompts before planning or deploying. Legacy non-interactive runs default to ISO.

| Entry point | `iso` | `import` |
|---|---|---|
| [Windows jump server](WINDOWS-JUMP.md) or [Windows workflow](.github/workflows/deploy-windows-jump.yml) | Artifactory ISOs, or local paths in PowerShell | Approved Artifactory profile for a single-disk OVF or OVA |
| [General workflow](.github/workflows/deploy-windows.yml) | Linux runner with staged ISOs | Calls the same Windows jump server job |
| `deploy.py` | Two local ISO files | Delegates JFrog access to PowerShell or accepts a verified converted QCOW2 |

| Operation | Result |
|---|---|
| `plan` | Validate the inputs and print a Kubernetes JSON List without accessing the cluster. JFrog plans may download files and convert locally. |
| `preflight` | Check the selected source and cluster without deploying. Available in both Actions workflows and the Python CLI. For direct PowerShell runs, use [Test-WindowsPreflight.ps1](scripts/Test-WindowsPreflight.ps1). |
| `deploy` | Run mandatory checks on every attempt. When they pass, provision the VM, start it paused, upload the media and print VNC commands. |
| `finalize` | ISO only. After Windows Setup and shutdown, detach both DVDs and boot from the original installed disk. |

## Automatic validation before deployment

Every `deploy` invocation checks the resolved settings, verified local media and target cluster before creating a namespace, provisioning storage, starting a VM or uploading data. Windows also checks host tools, cache space and the selected JFrog files. Linux validates both staged ISOs. Direct QCOW2 imports validate the supplied digest, format and capacity. Use the whole `scripts` folder, including [preflight_cluster.py](scripts/preflight_cluster.py).

A failed check, missing validation result or failure to save a requested report stops deployment. Warnings remain visible and allow deployment. Neither `--non-interactive` nor a previous successful standalone check bypasses validation. `plan` and `Fetch` retain their existing local preparation behavior. `finalize` checks the existing VM, shutdown state and original disk identity independently.

Use `preflight` to check readiness before a change window. Each `deploy` repeats the checks in the same process that will use the selected context and rendered VM plan. A standalone check flags occupied names. On a retry, deployment verifies ownership, hardware, disk identities and media fingerprints before allowing a matching interrupted installation to resume. It counts only additional storage requests against quota. Inspect existing resources before retrying a stopped VM.

## Import with a trusted profile

Configure [the jump server and its named profiles](WINDOWS-JUMP.md#import-from-artifactory). For a prepared VMware export with a single supported VMDK, run this in PowerShell and choose `2`. Supply a profile name when prompted. Leave Windows credentials out of the pipeline.

```powershell
.\scripts\Deploy-Windows.ps1 -Operation Plan -ConfigPath "$HOME\jump-server.json"
```

Alternatively, start Python on that jump server. Supply the same configuration and profile, or enter them at the prompts. Set the target namespace in advance or add `--create-namespace` on interactive Deploy.

```powershell
python .\scripts\deploy.py plan --source import --jump-config "$HOME\jump-server.json" --import-profile ws01-ova
```

For a Windows guest already [converted using virt-v2v](IMPORT.md#convert-a-vmware-export), you may pass a standalone, checked QCOW2 directly to Python. This skips JFrog. Use its post-conversion SHA-256 and match the converted firmware and driver. The local output from `virt-v2v` may need a `.qcow2` suffix. Confirm its format first.

```bash
python3 scripts/deploy.py plan --source import --disk-image /secure/ws-import.qcow2 \
  --disk-sha256 "$DISK_SHA256" --firmware uefi --disk-bus virtio \
  --name ws-import --namespace winimport --storage-class longhorn --disk-size 100
```

For either import path, change `plan` to `deploy` after review. Expect a single upload DataVolume and a VM without a guest NIC. Use the console to [verify Windows](IMPORT.md#test-the-first-boot) before [network cutover](IMPORT.md#connect-the-guest-and-cut-over). The script will reject `finalize` for imported disks. Use the manual guide when several disks are required.

## Run a fresh installation interactively

Extract the ZIP, open its `rke2-windows` directory and use **Python 3.9+** on macOS or Linux. The script uses the standard library. For cluster changes, put `kubectl` and the matching `virtctl` on your path and select your kubeconfig. See [cluster checks](README.md#check-the-cluster), [operator installation](README.md#install-the-add-ons) and [both ISO downloads](README.md#get-the-installation-media).

```bash
kubectl config current-context
kubectl get storageclass
python3 scripts/deploy.py deploy --create-namespace
```

Omit `--create-namespace` when the namespace already exists and you lack cluster-wide namespace permissions. Choose `iso`. The script asks for the VM name, namespace, StorageClass, CPU cores, RAM, OS disk size and both ISO paths. Type paths as plain text, including spaces, without surrounding quotes at the prompts. Press Enter to accept a displayed default. Check the target **context and namespace** before confirming.

To preview the same choices without any cluster access, run `python3 scripts/deploy.py plan`. The plan is for inspection. Use `deploy` to create resources so the script can track the generated disk identities.

### Complete Windows Setup

1. Run the two `virtctl` commands printed by `deploy` on a workstation with cluster access. Open VNC first, connect a viewer to `127.0.0.1` on port `5901`, then unpause in a second terminal. If your context has a different name on the workstation, use its local name for the same cluster.
2. Follow [Windows Setup](README.md#install-windows). Select Desktop Experience, then load `viostor\2k25\amd64` or `viostor\2k22\amd64` from the VirtIO DVD. Select the blank disk that matches **your configured size**. Press a key to boot the DVD only the first time.
3. Install the VirtIO drivers and guest agent. Confirm the installed system works and shut down from Windows. Wait for VM status `Stopped`.
4. Run the following command. Supply the **same** VM name and namespace when prompted. Confirm only after Setup has completed.

```bash
python3 scripts/deploy.py finalize
```

Reconnect VNC to verify sign-in. A running VMI confirms that the hypervisor started the VM. Check the Windows desktop, activation and agent separately. The script retains the two ISO volumes for recovery. It never deletes storage.

## Configure the deployment

Use flags for a single invocation or export environment variables for repeatable runs. Flags take precedence, followed by nonempty environment variables and then prompts or defaults. The script does not load `.env` files. Missing required settings fail in non-interactive mode. **`--non-interactive` authorizes writes for the chosen action** and skips confirmation.

| Flag | Environment | Value |
|---|---|---|
| `--source` | `DEPLOYMENT_SOURCE` | `iso` or `import`. |
| `--jump-config` | `JUMP_CONFIG_PATH` | Trusted Windows JSON for JFrog imports. |
| `--import-profile` | `IMPORT_PROFILE` | Name from the trusted JSON. Optional when there is only one. |
| `--disk-image` | CLI only | Local converted QCOW2 instead of a JFrog profile. |
| `--disk-sha256` | `DISK_SHA256` | Expected digest of a local converted disk. |
| `--firmware` | `IMPORT_FIRMWARE` | `bios`, `uefi` or `secure-uefi` for a local converted disk. |
| `--disk-bus` | `IMPORT_DISK_BUS` | `virtio`, `scsi` or `sata` for a local converted disk. |
| `--name` | `VM_NAME` | VM name, up to 45 lowercase letters, numbers or internal hyphens. Interactive default `ws01` or `ws-import`. Required in automation. |
| `--namespace` | `VM_NAMESPACE` | Target namespace, default `winlab` for ISO and `winimport` for imports |
| `--context` | `KUBE_CONTEXT` | Kubeconfig context, defaults to the current context locally |
| `--storage-class` | `STORAGE_CLASS` | Required RWO filesystem StorageClass for `plan`, `preflight` and `deploy` |
| `--report-path` | CLI only | Optional new JSON filename for `preflight` or `deploy`. Use `-ReportPath` in PowerShell. Existing files are never overwritten. |
| `--windows-iso` | `WINDOWS_ISO` | Windows installer .iso file |
| `--virtio-iso` | `VIRTIO_ISO` | Separate VirtIO driver .iso file |
| `--iso-root` | `ISO_ROOT` | Restrict resolved media paths to this directory. Relative paths start here. |
| `--cpu` | `CPU` | Positive whole number of cores, default 2 |
| `--memory` | `MEMORY` | Whole GiB, default 8, minimum 2. Use 4 or more for Desktop Experience. |
| `--disk-size` | `DISK_SIZE` | ISO default 80 GiB, minimum 32. Imports require at least the full rounded virtual size. |
| `--timeout` | `WAIT_SECONDS` | Seconds for each readiness wait and individual transfer, default 1800 for ISO and 7200 for imports |
| `--cdi-namespace` | `CDI_NAMESPACE` | Namespace of `cdi-uploadproxy`, default `cdi` |
| `--upload-proxy-url` | `UPLOAD_PROXY_URL` | Trusted HTTPS endpoint, optional. Otherwise the script opens a temporary loopback tunnel. |
| `--create-namespace` | CLI only | Allow creation of the namespace during `deploy`. The workflow expects an existing namespace. |

### Repeatable command-line example

Replace the context, StorageClass and paths with your own. Keep this shell open so all three invocations see the same values. Both `8` and `8Gi` denote eight GiB.

```bash
export KUBE_CONTEXT='rke2-lab'
export DEPLOYMENT_SOURCE=iso
export VM_NAMESPACE='winlab' VM_NAME='win-app-01'
export STORAGE_CLASS='longhorn'
export CPU=4 MEMORY=12Gi DISK_SIZE=120Gi
export WINDOWS_ISO="$HOME/Downloads/windows.iso"
export VIRTIO_ISO="$HOME/Downloads/virtio-win.iso"
python3 scripts/deploy.py plan --non-interactive
```

Review the generated resources. Then provision them in the existing namespace.

```bash
python3 scripts/deploy.py deploy --non-interactive \
  --report-path "$HOME/preflight-$(date -u +%Y%m%dT%H%M%SZ).json"
```

After installation and shutdown, switch to the original OS disk.

```bash
python3 scripts/deploy.py finalize --non-interactive
```

The VM uses names such as `win-app-01-windows-iso`, `win-app-01-virtio-iso` and `win-app-01-os`. The media requests start at 12 GiB and 2 GiB and grow for larger images. Include room for scratch claims and storage overhead. **Use either the script or the manual manifests for a given VM.** The manual guide uses shared example names and lacks the automation ownership metadata.

## Set up GitHub Actions

From the repository's **Actions** tab, select a workflow, choose **Run workflow** and use the reviewed default branch. All four workflows start on demand. A push alone cannot deploy a VM.

| Workflow | Where it runs | When to use it |
|---|---|---|
| **Validate KubeVirt toolkit** | GitHub-hosted Windows and Linux | Check the scripts with synthetic media, simulated services and disk conversion tests. No corporate credentials or runner are needed. |
| **Package Windows Server transfer** | GitHub-hosted Linux | Build the kit with or without the briefing. Follow the [transfer guide](TRANSFER.md) to verify the inner ZIP and checksum. |
| **Windows Server on KubeVirt via Windows jump host** | Self-hosted Windows | Use this for either JFrog source. Choose `iso` or `import`, then start with `preflight`. |
| **Windows Server on KubeVirt** | Self-hosted Linux for ISO, Windows for import | Use locally staged ISOs on Linux or delegate an import to the Windows workflow. |

The hosted validation workflow belongs to the source project. It uses the standalone publisher and its tests, which are excluded from the corporate transfer kit. A green hosted run checks the code. Only a preflight on your runner can check your actual media, permissions and cluster.

**Before the Windows runner is available**, you can validate and package the project. Wait to dispatch a deployment job until the runner shows as online and idle in **Settings → Actions → Runners**. Jobs wait in the queue when there is no matching runner. For both JFrog routes, follow the [Windows setup checklist](WINDOWS-JUMP.md#optional-windows-github-actions-runner). Set `JUMP_CONFIG_PATH` and `KUBEVIRT_CONTEXT` only after the file and context exist under the runner account.

Check in the entire `scripts` and `.github/workflows` directories together. The general workflow references the Windows workflow by its local path. Both must be present on the default branch. Keep media, exports, kubeconfigs, private JSON and token values outside the repository.

**For JFrog imports**, configure only the [Windows runner and environment](WINDOWS-JUMP.md#optional-windows-github-actions-runner) if you do not need Linux ISO jobs. Both forms route imports to `kubevirt-windows`. Do not store the JFrog token in any form input.

### Prepare the Linux ISO runner

1. Include the hidden `.github` directory when copying the package. The [manual dispatch workflow](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onworkflow_dispatch) must be on the default branch. Select that branch when running it. The workflow skips jobs for other refs.
2. Use a trusted, isolated [self-hosted Linux runner](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/use-in-a-workflow) with labels `self-hosted`, `linux` and `kubevirt`. Use a current runner compatible with [checkout v7](https://github.com/actions/checkout/releases/tag/v7.0.1), Python 3.9+, Bash, `kubectl` and matching `virtctl` in the runner service's PATH. The runner must reach the cluster API for deployment.
3. Stage the verified media in a **read-only** directory outside the checkout. By default the runner should be able to read `/srv/kubevirt/isos/windows.iso` and `/srv/kubevirt/isos/virtio-win.iso`. Use paths relative to that directory in the form. GitHub cannot read files from the computer on which you open the form. Keep the ISOs out of Git and workflow artifacts.
4. Create or select the target namespace ahead of time. Use a dedicated runner identity with the access described below. Interactive VNC access can use a separate human identity.
5. In **Settings → Environments**, create `kubevirt`. Restrict deployments to your trusted default branch and configure reviewers where appropriate. Use branch protection and keep untrusted pull request code off this runner. See [environment controls](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments) and [GitHub's security guidance](https://docs.github.com/en/actions/reference/security/secure-use).

### Environment variables and secret

Configure these on the `kubevirt` GitHub environment. The target cluster and namespace stay outside the dispatch form.

| Name | Type | Purpose |
|---|---|---|
| `KUBEVIRT_CONTEXT` | Variable | Required for preflight, deploy and finalize. Exact context in the runner's kubeconfig. |
| `KUBEVIRT_NAMESPACE` | Variable | Existing namespace, default `winlab` |
| `KUBEVIRT_ISO_ROOT` | Variable | Absolute directory on the runner, default `/srv/kubevirt/isos` |
| `CDI_NAMESPACE` | Variable | Default `cdi` |
| `CDI_UPLOAD_PROXY_URL` | Variable | Optional validated HTTPS endpoint accessible to the runner |
| `KUBECONFIG_B64` | Secret | Optional base64-encoded, self-contained, scoped kubeconfig. Omit to use the runner's preconfigured authentication. |

Prefer a scoped, short-lived identity. If you use the secret, include the correct context and embedded certificate material. Never commit the kubeconfig or use the RKE2 administrator file as a runner credential. Base64 only encodes the data. The workflow decodes the secret to a restrictive temporary file, removes it on shell exit and leaves it out of the offline plan. For example, with GitHub CLI authenticated to the intended repository, this sends a prepared scoped file to the environment without printing it.

```bash
base64 < /secure/path/runner.kubeconfig | tr -d '\n' |
  gh secret set KUBECONFIG_B64 --env kubevirt
```

Both workflows offer an optional `preflight` dispatch. The [Windows preflight](WINDOWS-JUMP.md#run-the-preflight) checks the jump server identity for JFrog sources. The Linux check uses the actual runner-relative ISO paths.

### Access checklist

- **Cluster scope** — read the chosen StorageClass and use standard API discovery. The workflow does not install operators or create namespaces.
- **VM namespace** — get/create/patch VirtualMachines, get VMIs, update `virtualmachines/start` in `subresources.kubevirt.io`, get/create DataVolumes, get PVCs, list events, and create `uploadtokenrequests` in `upload.cdi.kubevirt.io`. CDI versions that add the upload annotation through `virtctl` may also need PVC update. Verify the requirements against the deployed version.
- **CDI namespace** — for the temporary tunnel, read the upload service and pods, list/watch pods and create `pods/portforward`. If this access is too broad, provide a trusted HTTPS upload endpoint and omit the tunnel permissions. The temporary tunnel uses an automatically assigned `127.0.0.1` port and skips only the local proxy certificate check. External endpoints use normal certificate validation.
- **Operator workstation** — allow VNC, unpause and guest information access to the VM as appropriate. The runner can finish its first job before the operator connects.

### Find the validation report

Both workflows publish a JSON report for each `deploy` or standalone `preflight` run. In GitHub Actions, open the workflow run, select **Summary**, then download the matching archive under **Artifacts**. Extract `preflight.json`.

| Runner that performed the checks | Artifact name |
|---|---|
| General workflow with staged ISOs on Linux | `kubevirt-preflight-linux-<run_id>-<run_attempt>` |
| Windows workflow with JFrog ISOs or an import, including imports delegated by the general workflow | `kubevirt-preflight-windows-<run_id>-<run_attempt>` |

The workflows request seven days of [artifact retention](https://docs.github.com/en/actions/how-tos/writing-workflows/choosing-what-your-workflow-does/storing-and-sharing-data-from-a-workflow). Adjust `retention-days` in both workflows if your repository has a shorter limit. The pinned [upload action](https://github.com/actions/upload-artifact/releases/tag/v7.0.2) targets GitHub.com. Use a compatible runner with outbound artifact access. On [GitHub Enterprise Server](https://github.com/actions/upload-artifact#ghes-support), select and pin the supported action release for your installation before enabling the jobs.

The script writes the report before making cluster changes. GitHub Actions collects it after the command finishes, including failures. A missing, unreadable or incomplete report fails the collection step and triggers a short failure summary. The upload step selects only this run's JSON. It never selects the workspace, kubeconfig or media cache. Restrict access to workflow runs because reports can include context, namespace, VM and profile names.

- A `FAIL` result blocks deployment. Resolve the failing check and rerun with the same intended inputs. `WARN` results are advisory. Inspect checks the deployment identity could not verify.
- If the report passed but the job failed, inspect the deployment and upload steps. A later transfer or admission failure leaves the original validation result intact. An artifact upload failure cannot undo cluster changes.
- If the runner never starts, loses connectivity or is terminated, the report may not reach GitHub. Check the run log and cluster state before retrying.

To display the failed checks and warnings in an extracted report, run this from the download folder.

```powershell
$report = Get-Content -LiteralPath .\preflight.json -Raw | ConvertFrom-Json
$report.checks | Where-Object { $_.status -ne 'PASS' } |
    Format-Table scope, check, status, message -Wrap
```

### Run the workflow

Open **Actions → Windows Server on KubeVirt → Run workflow**. Enter the source, VM name, StorageClass, CPU, memory and disk size in whole GiB. Select `preflight` for checks alone or `deploy` to check and then provision in one run. Review the [validation report](#find-the-validation-report).

- **Import** — select `import` and supply `import_profile` from the Windows configuration. The Linux ISO fields are ignored. Review `plan`, then dispatch `deploy` with the same settings. Connect to VNC, verify an isolated boot and follow the [cutover procedure](IMPORT.md#connect-the-guest-and-cut-over). Stop here.
- **Fresh install** — select `iso`, leave `import_profile` empty and enter the two runner-relative ISO paths. Follow the three phases below.

1. Select **plan** to validate the runner's media access and inspect the rendered objects in the log. This phase makes no cluster calls.
2. Select **deploy** with the same inputs. The runner repeats validation automatically. Wait for the VNC instructions in the log. Complete Setup on your workstation and shut down Windows.
3. Select **finalize** with the same VM name and environment. This phase reads the existing VM and ignores the media and sizing inputs. Check sign-in after boot.

Operations for the same VM name share a concurrency group. Linux jobs allow 120 minutes and Windows jobs allow 360 minutes. A job does not remain open during the manual Windows installation.

## Retry safely

- **Interrupted upload** — use the original settings and identical media or converted disk. The script reuses completed uploads and retries incomplete ones when CDI reports `UploadReady`. An interrupted transfer can restart at byte zero.
- **Collision or mismatch** — the script checks management labels, configuration fingerprints, DataVolume identities and the OS PVC identity. It stops on conflicts. Inspect the existing objects before retrying. Use a new name for a different installation. This tool does not resize a live VM.
- **Stopped imported VM** — inspect the recorded disk identity and start manually with `virtctl -n NAMESPACE start VM_NAME --paused`. The script does not reinstall or reconnect its network.
- **Stopped installation VM** — if Setup has completed, run `finalize`. Otherwise inspect the guest and, if appropriate, resume manually with `virtctl -n NAMESPACE start VM_NAME --paused` and reconnect VNC. A populated disk alone cannot prove Windows was installed.
- **Timeout** — inspect `kubectl -n NAMESPACE get vm,vmi,dv,pvc,pods` and namespace events. Review [common failures](README.md#troubleshooting). Use the actual VM-specific names when inspecting disks. Resolve the cause before increasing timeouts.
- **Testing.** Run `python3 -B -m unittest discover -s tests -v` for offline planning and simulated lifecycle tests. Put `qemu-img` on PATH to include actual OVF and OVA disk conversion checks. Use the hosted validation workflow to run both the Linux and Windows suites. Verify live RKE2 deployment and guest startup in a test environment.
