# Windows Server on RKE2 · Quick start

**Repository → corporate laptop → JFrog Artifactory → Windows jump server → RKE2**

Use this route for a fresh Windows Server installation or an existing single-disk VMware VM. Start with a [ready RKE2 cluster](README.md#check-the-cluster), KubeVirt, CDI, a KVM worker and a filesystem StorageClass that supports ReadWriteOnce. The jump server needs a scoped kubeconfig, Python 3.9+, `kubectl`, matching `virtctl` and a VNC viewer. Imports also need `qemu-img.exe`. See the [full walkthrough](README.md#deploy-through-the-windows-jump-server) for permissions, media preparation and recovery.

**Before transfer**, distribute the reviewed `scripts\Publish-WindowsTransfer.ps1` independently to both Windows hosts. It is deliberately outside the transfer ZIP. Verify the script through your approved software channel. Use PowerShell 7 or Windows PowerShell 5.1 with a current .NET Framework. Run each block on the named machine and stop on errors.

## 1. Build the kit and move it to the laptop

From a reviewed Git checkout, run the following at the project root. On Windows, replace `python3` with `py -3`. If you already have an approved transfer ZIP, go straight to the transfer instructions below the commands.

```bash
python3 -I scripts/package_transfer.py list
python3 -I scripts/package_transfer.py build
```

The build uses committed `HEAD`. Confirm the source and ZIP hash printed by the builder. Without Git metadata it records `local-snapshot`. For a GitHub build, run **Actions → Package Windows Server transfer → Run workflow** and extract the outer artifact. Use the inner deployment ZIP.

Move `dist/rke2-windows-transfer.zip` and its `.sha256` file through your approved, scanned transfer channel. Obtain the approved ZIP SHA-256 separately from the release record. **Keep that same digest for both hosts.** To include the slides and diagrams, build with `--include-briefing`, publish `rke2-windows-transfer-briefing.zip` and add `-Briefing` only when receiving.

## 2. Publish from the corporate laptop

Open PowerShell in the folder with the standalone script and the original transfer ZIP. Replace the example URL, Generic repository and folder. Use a laptop token with read and deploy permissions, without delete or overwrite rights.

```powershell
$target = @{
    ArtifactoryUrl = 'https://jfrog.example.invalid/artifactory'
    Repository = 'generic-local'
    Folder = 'team/windows-server'
}
.\Publish-WindowsTransfer.ps1 @target -PackagePath .\rke2-windows-transfer.zip
if ($LASTEXITCODE -ne 0) { throw 'Stop. Publication failed.' }
```

Enter the independently approved digest. Verify the target before confirming and enter the token at the hidden prompt. The script checks and extracts the kit locally, uploads the original ZIP and `SHA256SUMS.txt`, then reads both back. Continue only after **Publication verified**. Pass the target settings and verified URL to the jump-server operator.

## 3. Receive on the Windows jump server

Start a new PowerShell console in the folder containing the approved standalone script. Use the same target values and approved ZIP digest, with a **read-only** JFrog token.

```powershell
$target = @{
    ArtifactoryUrl = 'https://jfrog.example.invalid/artifactory'
    Repository = 'generic-local'
    Folder = 'team/windows-server'
}
$stage = Join-Path $HOME ('rke2-' + [guid]::NewGuid().ToString('N'))
.\Publish-WindowsTransfer.ps1 @target -Receive -Destination $stage
if ($LASTEXITCODE -ne 0) { throw 'Stop. Download or verification failed.' }
Set-Location -LiteralPath (Join-Path $stage 'rke2-windows')
Get-Content .\SOURCE.txt
```

Confirm the expected revision and package. Look for **Download verified and extracted**. The verified files are now local. No VM has been created. Keep this console open for the remaining steps.

## 4. Configure media and select the VM

```powershell
$config = Join-Path $HOME 'jump-server.json'
if (!(Test-Path -LiteralPath $config)) {
    Copy-Item .\examples\jump-server.example.json -Destination $config
}
notepad.exe $config
```

**The kit excludes VM media.** Stage your approved files in JFrog separately and set `ArtifactoryUrl` to the media service URL. Use repository-relative artifact paths and approved **media** hashes. Keep tokens out of JSON. Save and close the editor.

- **Fresh ISO.** Set `WindowsArtifact`, `VirtioArtifact`, `WindowsSha256` and `VirtioSha256`. Use [Windows and VirtIO media](README.md#get-the-installation-media) staged in JFrog.
- **OVF/OVA.** Configure [one approved import profile](WINDOWS-JUMP.md#import-from-artifactory). Match firmware and controller, verify the boot driver, then set `BootDriverReady` to `true`. For OVF, keep the descriptor and its VMDK together and set `DiskSha256` as well as `Sha256`. See [manual migration](IMPORT.md) for other disk layouts.

Replace the kubeconfig path, context and `YOUR_CLASS`. This example uses an existing namespace. Set `$source` to `'iso'` or `'import'` on the first line. Memory and disk sizes are in GiB. For an import, use the matching profile (`ws01-ova` or `ws02-ovf` in the example) and size the disk for its full virtual capacity.

```powershell
$source = 'iso'
$env:KUBECONFIG = "$HOME\.kube\config"
$vm = @{
    Source = $source
    ConfigPath = $config
    KubeContext = 'rke2-lab'
    StorageClass = 'YOUR_CLASS'
    VMName = 'ws01'
    Namespace = 'winlab'
    Cpu = 2
    Memory = 8
    DiskSize = 80
}
if ($source -eq 'import') {
    $vm.ImportProfile = 'ws01-ova'
    $vm.VMName = 'ws-import'
    $vm.Namespace = 'winimport'
    $vm.DiskSize = 120
}
```

## 5. Validate, review and deploy

If you need a new namespace and have permission to create it, run `$vm.CreateNamespace = $true` now. Use the read token for the media repository when prompted.

```powershell
$check = Join-Path $HOME ("preflight-{0}.json" -f [guid]::NewGuid())
.\scripts\Test-WindowsPreflight.ps1 @vm -ReportPath $check
if ($LASTEXITCODE -ne 0) { throw "Stop. Review $check" }
.\scripts\Deploy-Windows.ps1 @vm -Operation Plan
```

Review warnings, namespace, VM size, disks and network. Plan can download and convert media. **The next block changes the cluster. Run it only after a successful plan review.** Deployment repeats preflight and blocks cluster changes if checks fail. Confirm the intended target when prompted.

```powershell
$report = Join-Path $HOME ("preflight-deploy-{0}.json" -f [guid]::NewGuid())
.\scripts\Deploy-Windows.ps1 @vm -Operation Deploy -ReportPath $report
```

Keep both reports. They cover validation. Confirm Windows startup in step 6. [GitHub Actions runs](AUTOMATION.md#find-the-validation-report) publish the validation report as a run artifact. Direct PowerShell runs save it locally.

## 6. Verify Windows through the console

Run the printed VNC proxy command in another PowerShell window with the same `KUBECONFIG`. Connect to `127.0.0.1` on port `5901`. For a paused VM, run the printed unpause command in the original console.

**OVF/OVA only.** Skip Windows Setup and `Finalize`. Sign in locally with the guest network disconnected, verify applications and data after a restart, and [isolate the source before cutover](IMPORT.md#connect-the-guest-and-cut-over).

**ISO only.** Press Space at the initial DVD prompt. Choose Desktop Experience. Load `viostor\2k25\amd64` for Server 2025 or `viostor\2k22\amd64` for 2022 from the VirtIO DVD. Install to the blank OS disk. Ignore subsequent DVD prompts. Install the VirtIO drivers and guest agent, then shut Windows down. Once the VM is `Stopped`, run the following in the original console.

```powershell
if ($vm.Source -ne 'iso') { throw 'Do not finalize an imported VM.' }
.\scripts\Deploy-Windows.ps1 -Operation Finalize -Source iso -ConfigPath $config `
    -KubeContext $vm.KubeContext -Namespace $vm.Namespace -VMName $vm.VMName
```

Reconnect VNC and confirm sign-in without the DVDs.

**The jump-server procedure ends here.** Record the release, target and boot result. For failed checks or an interrupted upload use [recovery guidance](README.md#recover-a-corporate-deployment).

## Manual alternatives

Use the following alternatives only if you are **not** using the jump-server procedure for this VM.

**Manual import.** Use the [OVF or OVA import guide](IMPORT.md) for several disks or when Windows needs driver preparation. Skip the following manual steps if using the script.

1. Export the powered-off VM as a VMware OVA or a complete OVF folder with every disk. Record the firmware type and keep a rollback copy.
2. [Convert and verify the disks](IMPORT.md#convert-a-vmware-export). Use the [import manifest](manifests/vm-import.yaml) with one upload DataVolume per disk, sized for its virtual capacity.
3. [Upload the disks](IMPORT.md#upload-the-converted-disks), sign in through VNC with networking disconnected and check a second boot. Connect the guest only after isolating the source.

**Fresh installation from ISO**

Install **Windows Server 2025 Desktop Experience** as `winlab/ws01`. Server 2022 uses the same files and a different driver folder. Use a fresh namespace. Run commands from the extracted folder in Bash or Zsh on macOS or Linux. Stop on unexpected errors.

**Before you start.** Have an RKE2 kubeconfig, `kubectl`, `curl`, a VNC viewer and a Linux AMD64 worker with KVM, two available CPUs and more than 8 GiB free RAM. Choose a dynamic RWO filesystem StorageClass with room for 94 GiB of volumes, up to 14 GiB of scratch space and overhead. For node-local disks use `WaitForFirstConsumer` binding. [Check the cluster first](README.md#check-the-cluster) if any of this is uncertain.

### 1. Check the cluster and tools

```bash
kubectl config current-context
kubectl version
kubectl get nodes -L kubernetes.io/arch
kubectl get storageclass
kubectl get crd kubevirts.kubevirt.io cdis.cdi.kubevirt.io
```

- **Both CRDs return `NotFound`?** This is expected on a fresh cluster. [Choose versions, fetch the tools and install both add-ons](README.md#choose-your-versions), then resume at step 2. The pinned example uses Kubernetes 1.35–1.37, KubeVirt v1.10.0 and CDI v1.67.0.
- **Already installed?** Keep the existing operators. Run `kubectl get kubevirts -A` and `kubectl get cdis.cdi.kubevirt.io`. Use a matching `virtctl`. For v1.10.0 run the following once. For other versions see [tool selection](README.md#choose-your-versions). Resolve partial installs before continuing.

```bash
bash scripts/fetch-tools.sh
export PATH="$PWD/tools:$PATH"
virtctl version
kubectl get nodes -l kubevirt.io/schedulable=true
kubectl -n cdi get svc cdi-uploadproxy
```

Use the same cluster context and `PATH` in both terminals. Examples assume the upstream `cdi` namespace.

### 2. Get both ISOs

Download the **64-bit ISO** in your language from [Microsoft Server 2025](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2025) or [Server 2022](https://www.microsoft.com/en-us/evalcenter/download-windows-server-2022). Register if prompted. Save it as `windows.iso` in this folder. Evaluation expires in 180 days and needs internet activation within 10 days. Use licensed media for production.

```bash
base=https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/archive-virtio
curl -fL --proto '=https' --proto-redir '=https' --retry 3 \
  "$base/virtio-win-0.1.302-1/virtio-win-0.1.302.iso" -o virtio-win.iso
file windows.iso virtio-win.iso
ls -lh windows.iso virtio-win.iso
```

Expect DVD images, several GB for Windows and about 837 MiB for VirtIO. [Verify the downloads](README.md#get-the-installation-media) before uploading.

### 3. Create the disks and start paused

**Terminal A** — Set `SC` to the exact name from `kubectl get storageclass`. Stop if `winlab` already exists. Starting now lets Kubernetes place the disks together on storage that waits for a consumer.

```bash
SC='YOUR_CLASS'
kubectl get storageclass "$SC" &&
kubectl create namespace winlab &&
sed "s/STORAGE_CLASS/$SC/g" manifests/volumes.yaml | kubectl create -f - &&
kubectl apply -f manifests/vm-install.yaml &&
virtctl -n winlab start ws01 --paused
```

```bash
kubectl -n winlab wait --for='jsonpath={.status.phase}=UploadReady' \
  dv/windows-iso dv/virtio-iso --timeout=15m
```

### 4. Upload the DVDs

**Terminal B** — Check the cluster context first. Keep the port forward running until both uploads finish.

```bash
kubectl config current-context
kubectl -n cdi port-forward --address=127.0.0.1 svc/cdi-uploadproxy 18443:443
```

**Terminal A** — Confirm B says `Forwarding from 127.0.0.1:18443`. Use `--insecure` only for this trusted local tunnel. It skips the upload proxy certificate check.

```bash
virtctl -n winlab image-upload dv windows-iso --no-create \
  --image-path=windows.iso --uploadproxy-url=https://127.0.0.1:18443 --insecure
virtctl -n winlab image-upload dv virtio-iso --no-create \
  --image-path=virtio-win.iso --uploadproxy-url=https://127.0.0.1:18443 --insecure
kubectl -n winlab wait --for='jsonpath={.status.phase}=Succeeded' \
  dv/windows-iso dv/virtio-iso dv/ws01-os --timeout=15m
kubectl -n winlab wait --for='jsonpath={.status.printableStatus}=Paused' \
  vm/ws01 --timeout=15m
```

All three volumes should reach `Succeeded`. Stop the tunnel in B with **Ctrl+C**. If a wait times out, [inspect the events](README.md#troubleshooting) before retrying.

### 5. Install Windows

**Terminal B** — Run the proxy and connect your viewer to host `127.0.0.1`, port `5901` (TigerVNC uses `127.0.0.1::5901`). The paused screen may be blank.

```bash
virtctl -n winlab vnc ws01 --proxy-only --port=5901
```

**Terminal A** — Run this, focus the VNC window and press **Space** at the DVD prompt.

```bash
virtctl -n winlab unpause vm ws01
```

1. Choose **Install Windows Server**, the **Desktop Experience** edition and a clean installation. Choose **Custom** if offered.
2. On the disk screen choose **Load driver → Browse**. On the VirtIO DVD select `viostor\2k25\amd64` for 2025 or `viostor\2k22\amd64` for 2022. Load the compatible storage driver.
3. Select only the new **~80 GiB unallocated disk**. Continue. **Ignore the DVD prompt on every reboot.**
4. Set a unique Administrator password. Use the viewer's **Send Ctrl+Alt+Del**. From the VirtIO DVD run `virtio-win-gt-x64.msi`, then `guest-agent\qemu-ga-x86_64.msi`. Reboot if prompted. Confirm networking, install updates and check activation with `slmgr /xpr`. If Ethernet is missing, use [the NetKVM folder for your release](README.md#choose-the-edition-and-driver).

### 6. Boot from the installed disk

Use **Shut down** inside Windows. In A, wait for `Stopped` before changing the VM.

```bash
kubectl -n winlab wait --for='jsonpath={.status.printableStatus}=Stopped' \
  vm/ws01 --timeout=10m &&
kubectl apply -f manifests/vm-installed.yaml &&
virtctl -n winlab start ws01
```

```bash
kubectl -n winlab wait --for=condition=Ready vm/ws01 --timeout=10m
kubectl -n winlab get vm,vmi,pvc
kubectl -n winlab wait --for=condition=AgentConnected vmi/ws01 --timeout=5m
virtctl -n winlab guestosinfo ws01
```

Reconnect VNC using step 5 without unpausing. **Success** means Windows reaches sign-in with both DVDs detached and your settings intact. Keep `ws01-os`. For [private RDP access](README.md#connect-over-rdp), [maintenance and cleanup](README.md#operate-and-recover-the-vm) or [troubleshooting](README.md#troubleshooting), use the full guide.
