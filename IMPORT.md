# Import a Windows Server VM from OVF or OVA

Use this path to move an **existing Windows installation** to RKE2. Convert its virtual disks, upload each one to a KubeVirt DataVolume and boot the installed system. Skip Windows Setup, the blank disk and the installer DVD. The source VM's applications, data **and machine identity** travel with the disks.

**Automated route** — For a prepared single-disk VMware export, [configure an import profile](WINDOWS-JUMP.md#import-from-artifactory). Run `.\scripts\Deploy-Windows.ps1 -Operation Plan -ConfigPath "$HOME\jump-server.json"` and choose `2`, or select `import` in either [Actions workflow](AUTOMATION.md#set-up-github-actions). Review the plan. Deploy with identical values to run mandatory preflight checks and provision the guest. Check the [Actions report](AUTOMATION.md#find-the-validation-report) and [verify the isolated boot](#test-the-first-boot). Skip the manual creation and upload steps. The automation leaves the guest disconnected until you approve network cutover.

**Manual route** — For other VMware exports, [check the source](#prepare-the-source), [convert on Linux](#convert-a-vmware-export), [verify the disk](#verify-and-size-each-disk), [match the VM hardware](#match-the-virtual-hardware) and [upload from the jump server](#upload-the-converted-disks). For an approved, already converted QCOW2, start with the source inventory and skip conversion. Always [test the first boot offline](#test-the-first-boot) before connecting the guest.

| Source | What to supply |
|---|---|
| VMware `.ova` | One complete export archive. Give the file directly to `virt-v2v -i ova`. |
| VMware `.ovf` | The **directory** with one OVF descriptor, every referenced VMDK and any supplied manifest, certificate and related files. Preserve names and subdirectories. The XML descriptor alone contains no Windows disk. |
| Other appliance or standalone VMDK | Confirm the exporter, guest OS and disk format. Use a vendor-supported conversion or the [disk-only alternative](#convert-a-prepared-vmdk-on-windows) if Windows is already prepared. |
| KVM-ready QCOW2 | Obtain the conversion record identifying the boot disk, firmware, driver, virtual size and expected checksum for each file. |

This example uses a new namespace `winimport`, VM `ws-import` and uploaded system disk `ws-import-os`. The [import manifest](manifests/vm-import.yaml) creates one independent DataVolume and one VM. Use one provisioning method per VM. `Finalize` is for fresh ISO installations only. **Never pass an OVA, OVF or converted disk to an ISO input or `--archive-path`.**

## Prepare the source

1. **Inventory before export.** In Windows, open `msinfo32` and record BIOS Mode and Secure Boot State. Record CPU, RAM, disk capacities, controller types, disk order, boot partitions and drive letters. Capture NIC settings, application dependencies and service accounts. Check that you can sign in with an authorized local administrator while disconnected.
2. **Plan the outage and rollback.** Take a restorable application-consistent backup. Complete pending reboots, stop writes and shut down Windows cleanly. Use the hypervisor's export facility to produce a complete powered-off VM. Ask the source administrator to consolidate snapshots before export. Never copy a random snapshot delta, flat extent or suspended VM. Preserve the original export and backup unchanged.
3. **Check security dependencies.** Confirm recovery keys and a supported migration plan for BitLocker, virtual TPMs and persistent UEFI state. A disk copy cannot carry the source TPM's secrets. Stop if the converter cannot read the guest or a required security feature cannot be preserved. Use a workload-specific migration plan for domain controllers, clusters and replicated applications. Confirm licensing and reactivation requirements with the service owner.
4. **Keep copies apart.** A test copy can have the production hostname, domain account, static IP, secrets and scheduled jobs. The included VM has no guest NIC. Keep the source powered off during cutover and retain a rollback window. If the source resumes writes after a rehearsal, schedule a fresh export or an application-consistent final sync before switching over.

See [Microsoft BitLocker recovery](https://learn.microsoft.com/en-us/windows/security/operating-system-security/data-protection/bitlocker/recovery-overview) and [KubeVirt persistent TPM and UEFI state](https://kubevirt.io/user-guide/compute/persistent_tpm_and_uefi_state/).

### Obtain files from JFrog Artifactory

On the Windows jump server, use an access-controlled staging directory outside the project and a read-only account. Download the approved version through the Artifactory UI or [JFrog CLI](https://docs.jfrog.com/artifactory/docs/generic-files). For OVF, download the entire exported tree without flattening it. Obtain expected SHA-256 values from the approved export record. Verify **each** file before processing. Keep credentials and VM images out of Git, CI logs and public repositories.

Example for one OVA in PowerShell with an existing CLI server profile named `corp`. Change the repository path and use an empty directory. The same procedure works for a converted `.qcow2` by changing the path and filename.

```powershell
$stage = 'D:\VM-Transfer\ws-import'
New-Item -ItemType Directory -Path $stage -ErrorAction Stop | Out-Null
$expected = (Read-Host 'Approved SHA-256 for ws01.ova').Trim()
if ($expected -notmatch '^[0-9a-f]{64}$') { throw 'Expected a SHA-256 digest' }
jf rt dl 'vm-exports-local/ws01/v1/ws01.ova' "$stage/" --server-id=corp --flat=true --fail-no-op=true
if ($LASTEXITCODE -ne 0) { throw 'Download failed' }
$file = Join-Path $stage 'ws01.ova'
if ((Get-FileHash -LiteralPath $file -Algorithm SHA256 -ErrorAction Stop).Hash -ne $expected) {
    throw 'Checksum mismatch. Stop and quarantine the file.'
}
```

If only the jump server can reach Artifactory, transfer the verified package over an approved internal channel to the Linux conversion system. Return the converted disks and their new checksums to the jump server the same way. Alternatively, ask the image team for a prepared QCOW2 in a restricted Artifactory repository. The cluster only needs the upload from your client.

## Convert a VMware export

Use a trusted, isolated Linux conversion host with `virt-v2v`, `qemu-img`, a working libguestfs appliance and Windows first-boot support such as `rhsrvany.exe`. Use an approved signed VirtIO driver bundle for your Windows version. [Get the VirtIO ISO](README.md#get-the-installation-media) if your converter does not already have drivers. This ISO supplies drivers to the conversion tool. No Windows installation ISO is needed.

Provision space for the export, conversion scratch and all output disks. Use private storage and an unprivileged conversion account with access to the source. Work on a verified copy. Run these commands in **Bash on Linux**, stopping on any failure. The example uses the [VMware input mode](https://libguestfs.org/virt-v2v-input-vmware.1.html#input-from-vmware-ova) with [local file output](https://libguestfs.org/virt-v2v-output-local.1.html).

```bash
umask 077
virt-v2v --version
qemu-img --version
SRC='/srv/migration/in/ws01.ova'
# For an OVF export, use the folder instead of the .ova line above.
# SRC='/srv/migration/in/ws01-ovf'
export VIRTIO_WIN='/srv/migration/drivers/virtio-win.iso'
virt-v2v -i ova "$SRC" --print-source
```

Compare the detected guest and disks to your inventory before continuing. For OVF, follow the descriptor's `References` and `DiskSection` entries to locate each disk. Check the manifest if supplied. Stop for missing files, digest failures or unsupported encryption. Create the parent directory `/srv/migration/out` first. The command below creates a fresh output folder.

```bash
OUT='/srv/migration/out/ws-import'
mkdir -m 700 "$OUT" &&
virt-v2v -i ova "$SRC" -o local -os "$OUT" -of qcow2 -on ws-import \
  --block-driver virtio-blk &&
ls -lh "$OUT" &&
cat "$OUT/ws-import.xml"
```

The [virt-v2v manual](https://libguestfs.org/virt-v2v.1.html) describes Windows driver injection and the `--block-driver` option. Use a build that supports this option. Review warnings, especially failed Windows preparation or missing drivers. The output XML describes the converted guest. Compare its firmware and each `disk` source and target bus to the inventory. **Do not apply this libvirt XML to Kubernetes.**

The local disk files normally have names like `ws-import-sda` and `ws-import-sdb` without a filename extension. Confirm which contains Windows and its boot partition. Preserve every required disk. The following single-disk example assumes you verified `ws-import-sda` as the boot disk.

## Convert a prepared VMDK on Windows

**Optional alternative.** Skip this section after `virt-v2v`. Use this only if the Windows image already supports the target boot controller and you have a complete, supported VMDK. [QEMU's disk converter](https://www.qemu.org/docs/master/tools/qemu-img.html) copies disk contents. It cannot install Windows boot drivers, translate the OVF settings or configure the guest. For an unprepared VMware Windows guest, use the Linux route.

For a trusted OVA, inspect it with `tar.exe -tf D:\VM-Transfer\ws-import\ws01.ova`. Reject absolute paths, parent traversal, links and unexpected files. Extract the verified archive as a normal user into a **new empty directory** using `tar.exe -xf D:\VM-Transfer\ws-import\ws01.ova -C D:\VM-Transfer\unpacked`. For an OVF folder, skip extraction. Match the OVF disk reference to the VMDK. Use the top-level descriptor with its associated extents, never a `-flat.vmdk`, snapshot fragment or compressed member by itself.

With an approved Windows build of `qemu-img.exe` on PATH, inspect the source. Stop if any parent disk, external extent or backing chain is missing. Obtain a consolidated export if the disk depends on snapshots.

```powershell
$vmdk = 'D:\VM-Transfer\unpacked\ws01-disk1.vmdk'
$DiskImage = 'D:\VM-Transfer\ws-import\ws-import-os.qcow2'
if (Test-Path -LiteralPath $DiskImage) { throw 'Choose a fresh output path' }
qemu-img.exe info -f vmdk --output=json $vmdk
if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect the source disk' }
```

```powershell
qemu-img.exe convert -p -f vmdk -O qcow2 $vmdk $DiskImage
if ($LASTEXITCODE -ne 0) { throw 'Conversion failed' }
qemu-img.exe compare -f vmdk -F qcow2 $vmdk $DiskImage
if ($LASTEXITCODE -ne 0) { throw 'Disk comparison failed' }
qemu-img.exe check -f qcow2 $DiskImage
if ($LASTEXITCODE -ne 0) { throw 'QCOW2 check failed' }
qemu-img.exe info -f qcow2 --output=json $DiskImage
if ($LASTEXITCODE -ne 0) { throw 'Cannot inspect converted disk' }
Get-FileHash -Algorithm SHA256 -LiteralPath $DiskImage
```

Use `compare` only for a format-only conversion. A guest that `virt-v2v` adapted will intentionally differ from the source.

## Verify and size each disk

For Linux output, verify the selected image and calculate its digest **before** transfer. Run the equivalent checks for every data disk. On the Windows-only route, use the results from the previous section.

```bash
DiskImage="$OUT/ws-import-sda"
qemu-img info -f qcow2 --output=json "$DiskImage" &&
qemu-img check -f qcow2 "$DiskImage" &&
sha256sum "$DiskImage"
```

Check for `format` of `qcow2`, **no backing file or external data file**, and a successful consistency check. Use the [virtual size in bytes](https://www.qemu.org/docs/master/tools/qemu-img.html) to choose a DataVolume size. Divide by 1,073,741,824 and round **up** to whole GiB. The archive size and the compressed file size can both be much smaller than the actual disk.

For example, `virtual-size` of `85899345920` is 80 GiB, even if the download is 18 GiB. The template requests `100Gi`, which leaves room for this example. Increase it for larger disks. Plan for filesystem overhead, storage replication, quota and potentially a [temporary scratch volume](https://github.com/kubevirt/containerized-data-importer/blob/v1.67.0/doc/scratch-space.md) as large as **each** upload target. A larger claim does not automatically enlarge the Windows partition.

On the jump server, place the verified boot disk at the path below. Renaming the converted file is optional. Compare the digest to the one recorded **after conversion**, not the OVA checksum. Skip the transfer if you already converted locally.

```powershell
$DiskImage = 'D:\VM-Transfer\ws-import\ws-import-os.qcow2'
$expected = (Read-Host 'SHA-256 of the converted OS image').Trim()
if ($expected -notmatch '^[0-9a-f]{64}$' -or
    (Get-FileHash -Algorithm SHA256 -LiteralPath $DiskImage -ErrorAction Stop).Hash -ne $expected) {
    throw 'Converted image failed verification'
}
```

## Match the virtual hardware

Complete the [RKE2 prerequisites](README.md#check-the-cluster) and [KubeVirt and CDI setup](README.md#install-the-add-ons). Use a matching `virtctl`, `kubectl`, a VNC viewer and a scoped kubeconfig. Replace the ISO guide's example resource budget with your own. Work in the extracted project folder. Commands from this point run in Windows PowerShell or Bash, with `$DiskImage` set in terminal A. Run commands individually and **stop on errors**. In PowerShell, check `$LASTEXITCODE` after each native command.

```bash
kubectl config current-context
kubectl get nodes -l kubevirt.io/schedulable=true
kubectl get storageclass
kubectl -n cdi get svc cdi-uploadproxy
virtctl version
```

Edit a working copy of [manifests/vm-import.yaml](manifests/vm-import.yaml) at that path. Keep the original ZIP for reference. Replace `STORAGE_CLASS` with an exact dynamic RWO filesystem StorageClass. Set `storage` for each disk, and adjust guest CPU and memory together with the corresponding resource requests. For local storage, check that all disks can bind on one eligible KVM worker.

| Source configuration | Change in the VM document |
|---|---|
| Legacy BIOS | Keep `firmware.bootloader.bios: {}`. |
| UEFI without Secure Boot | Replace `bios: {}` with `efi: {secureBoot: false}` under `bootloader`. |
| UEFI with Secure Boot | Replace `bios: {}` with `efi: {secureBoot: true}` and add `smm: {enabled: true}` alongside `acpi` in `domain.features`. Confirm firmware, key and persistence requirements before attempting boot. |
| Windows prepared for VirtIO block | Keep `disk.bus: virtio` for the `viostor` driver. This matches the Linux command above. |
| Windows prepared for VirtIO SCSI | Set `disk.bus: scsi` for `vioscsi`. Use only when the converted guest supports it. |
| Windows known to boot from SATA AHCI | Set `disk.bus: sata` for the first boot if the SATA driver is enabled. Never assume a VMware SCSI driver works with a KubeVirt controller. |

See [KubeVirt firmware options](https://kubevirt.io/user-guide/compute/virtual_hardware/#biosuefi) and [Windows VirtIO drivers](https://kubevirt.io/user-guide/user_workloads/windows_virtio_drivers/). Keep `autoattachPodInterface: false`, without any `interfaces` or `networks`, for the [isolated first boot](https://kubevirt.io/user-guide/network/interfaces_and_networks/). Only the boot disk gets `bootOrder: 1`.

### Several disks in one export

Preserve the inventory mapping. For each additional disk, duplicate the DataVolume document with a unique name such as `ws-import-data` and its own capacity. Separate YAML documents with `---`. Add the matching entries to the existing VM lists. For example, append this item under `spec.template.spec.domain.devices.disks`, keeping the `os` entry.

```yaml
- name: data
  disk:
    bus: virtio
```

Append the following under `spec.template.spec.volumes`.

```yaml
- name: data
  dataVolume:
    name: ws-import-data
```

If the system partition resides on a different disk from Windows, retain both disks and assign the first boot order to the one containing the bootloader. Supply all required volumes **before** starting the VM. Never concatenate VMDKs, initialize an imported Windows disk or reuse one claim for two images.

If Windows needs offline drivers, [add a temporary driver DVD](#optional-driver-media) now, before creating the VM.

## Upload the converted disks

**Terminal A** — Use a fresh namespace. If `winimport` already exists, stop and inspect it. Do not adopt existing claims. Ask the cluster owner for an empty namespace if you lack permission to create one. If renaming it, update both resource documents and every command. Run the server-side dry run and inspect the output before creating resources.

```bash
kubectl create namespace winimport
kubectl create --dry-run=server -f manifests/vm-import.yaml -o yaml
```

Confirm the target namespace, storage, firmware and lack of a guest NIC. Only then create the import resources.

```bash
kubectl create -f manifests/vm-import.yaml
virtctl -n winimport start ws-import --paused
kubectl -n winimport get vm,dv,pvc
kubectl -n winimport wait --for='jsonpath={.status.phase}=UploadReady' dv/ws-import-os --timeout=30m
```

Starting paused lets the scheduler select storage for `WaitForFirstConsumer`. The guest cannot execute until you unpause it. The VM may show `Provisioning` during transfer. For additional disks, wait for `UploadReady` on each DV. Do not wait for `Succeeded` until after uploading.

**Terminal B** — Verify that both terminals use the same context. Keep this temporary loopback tunnel open until every transfer finishes. Adjust the CDI namespace if your installation uses a different one.

```bash
kubectl config current-context
kubectl -n cdi port-forward --address=127.0.0.1 svc/cdi-uploadproxy 18443:443
```

**Terminal A** — Confirm B reports `Forwarding from 127.0.0.1:18443`. Verify `$DiskImage` points to the converted OS disk. [Upload the disk to the existing DataVolume](https://kubevirt.io/user-guide/storage/containerized_data_importer/). The `--insecure` option skips the upload proxy certificate check only. Use it only through this trusted local tunnel. With a trusted HTTPS upload proxy, use its URL and omit `--insecure`.

```bash
virtctl -n winimport image-upload dv ws-import-os --no-create --image-path="$DiskImage" --uploadproxy-url=https://127.0.0.1:18443 --insecure
```

For a second disk, set `$DiskImage` to its independently verified file and repeat the upload with `dv ws-import-data`. Check that each transfer succeeded. Upload time depends on actual disk size and connection speed. Allow extra time for CDI to convert QCOW2 and populate the volume.

```bash
kubectl -n winimport wait --for='jsonpath={.status.phase}=Succeeded' dv/ws-import-os --timeout=60m
kubectl -n winimport get dv,pvc
kubectl -n winimport wait --for='jsonpath={.status.printableStatus}=Paused' vm/ws-import --timeout=30m
kubectl -n winimport get pvc ws-import-os -o custom-columns=NAME:.metadata.name,UID:.metadata.uid,VOLUME:.spec.volumeName
```

Require **every** DataVolume to show `Succeeded` and the VM to show `Paused`. Record each disk claim's UID and volume name. Stop the tunnel in B with **Ctrl+C**. If any step fails, inspect the [import troubleshooting table](#troubleshoot-an-import).

## Test the first boot

**Terminal B** — Start the KubeVirt console proxy and connect your VNC viewer to `127.0.0.1` on TCP `5901`. The [graphical console](https://kubevirt.io/user-guide/user_workloads/accessing_virtual_machines/#accessing-the-graphical-console-vnc) works without a guest NIC.

```bash
virtctl -n winimport vnc ws-import --proxy-only --port=5901
```

**Terminal A** — Confirm isolation and resume the guest.

```bash
kubectl -n winimport get vmi ws-import -o yaml
```

Check for `autoattachPodInterface: false` and no guest interfaces in the VMI **before unpausing**. Stop if an unexpected interface is present.

```bash
virtctl -n winimport unpause vm ws-import
```

Expect the existing Windows boot screen. If Windows Setup appears, stop and recheck the disk mapping. Do not format any volume.

1. Allow device discovery and any `virt-v2v` first-boot tasks or restarts to finish. Reconnect VNC if necessary. Sign in with an existing authorized local account.
2. Check Disk Management, expected files and application data. Confirm the storage driver in Device Manager. Review event logs. Stage the signed NetKVM network driver and QEMU guest agent if needed. With no network, use approved files already on the disk or attach a temporary read-only VirtIO DVD as described below.
3. Shut down **inside Windows**. Wait for `Stopped`, start again and reconnect VNC. Confirm the same PVC UID, persistent settings, correct drive letters and a successful second sign-in. This start is unpaused.

```bash
kubectl -n winimport wait --for='jsonpath={.status.printableStatus}=Stopped' vm/ws-import --timeout=15m
virtctl -n winimport start ws-import
kubectl -n winimport get pvc ws-import-os -o custom-columns=NAME:.metadata.name,UID:.metadata.uid,VOLUME:.spec.volumeName
```

### Optional driver media

If you need a driver DVD, include an additional upload DataVolume before the initial start. Give it the name `ws-import-drivers` and a size sufficient for the ISO, typically `2Gi`. Follow the extra disk procedure above, but add `{name: drivers, cdrom: {bus: sata, readonly: true}}` to `disks` and `{name: drivers, dataVolume: {name: ws-import-drivers}}` to `volumes`. Leave the OS first in boot order. Upload the VirtIO ISO to this DV and wait for success along with the disks. Use the [driver folders for your Windows release](README.md#choose-the-edition-and-driver). Remove only the two `drivers` entries with `kubectl -n winimport edit vm ws-import` while stopped. The ISO installer script's `Finalize` operation is incompatible with this VM.

## Connect the guest and cut over

**Only after acceptance of the isolated boot**, shut down the guest again and confirm the original machine is offline or fully isolated. Coordinate hostname, DNS, domain membership, IP changes and data consistency with the service owner. Do not let two copies serve requests with the same identity.

The [network merge patch](manifests/import-network-patch.yaml) adds a single VirtIO NIC using the pod network and masquerade. It replaces network lists and is for the supplied single-NIC example only. It forwards pod TCP 3389 to the guest. Review NetworkPolicy and Windows Firewall first. Use a site-specific configuration for different application ports, a routable LAN address or multiple interfaces. The [networking guide](https://kubevirt.io/user-guide/network/interfaces_and_networks/#masquerade) explains how the guest gets its address. Plan for DHCP on the new adapter.

```bash
kubectl -n winimport wait --for='jsonpath={.status.printableStatus}=Stopped' vm/ws-import --timeout=15m
kubectl -n winimport patch vm ws-import --type=merge --patch-file manifests/import-network-patch.yaml --dry-run=server -o yaml
```

Inspect the proposed VM. Verify the firmware and original disks are unchanged. After approval, apply the patch and check the restarted guest.

```bash
kubectl -n winimport patch vm ws-import --type=merge --patch-file manifests/import-network-patch.yaml
virtctl -n winimport start ws-import
kubectl -n winimport wait --for=condition=Ready vm/ws-import --timeout=15m
kubectl -n winimport get vm,vmi,dv,pvc
```

Reconnect VNC. Verify DNS and time, activation, expected network access and application transactions. If the QEMU guest agent is installed, check `virtctl -n winimport guestosinfo ws-import`. Confirm monitoring and a tested backup restore. Kubernetes `Ready` alone cannot confirm Windows health. Keep the original export and source VM until the rollback window closes.

**Rollback** — Stop traffic and shut down the imported guest. Ensure it cannot restart or contact the network. Reconcile writes made after cutover with the application owner before reactivating the source and reverting DNS or load balancer changes. Preserve the imported DataVolumes for investigation. Deleting a DataVolume, its PVC or the namespace can destroy the imported disk.

## Troubleshoot an import

```bash
kubectl -n winimport describe dv ws-import-os
kubectl -n winimport describe vm ws-import
kubectl -n winimport get pods,pvc
kubectl -n winimport get events --sort-by=.metadata.creationTimestamp
```

| Symptom | What to check |
|---|---|
| Missing VMDK, manifest mismatch or unsupported OVA | Verify provenance and every file. Re-export with complete extents or use the vendor's supported converter. Keep the manifest intact. |
| DV waits for a consumer or upload pod | Check the paused start request, eligible KVM nodes, common storage placement, quota and scratch claims. Inspect events before retrying. |
| Interrupted upload | Confirm the target DV and PVC identity. Retry only the matching incomplete image once the DV is `UploadReady` again. A new transfer may restart at byte zero. Never re-upload over a completed system disk. |
| Destination too small | Check the virtual size, filesystem overhead and scratch capacity. Correct the sizing with the storage owner or create a fresh, uniquely named target. Do not shrink the source. |
| No boot device or EFI shell | Check BIOS versus UEFI, Secure Boot and EFI boot partition location. Verify the boot order. Use approved Windows recovery media for boot repair on a copy if required. |
| `INACCESSIBLE_BOOT_DEVICE` | Check `viostor` versus `vioscsi` and disk bus. Reconvert from the preserved source with the right signed driver. A driver ISO alone cannot fix an inaccessible system disk. |
| BitLocker recovery prompt | Stop and follow the owner's authorized recovery procedure with the escrowed key. Verify TPM and firmware requirements. |
| No network | Expected until cutover. After the patch, check NetKVM, DHCP, stale static IP configuration, DNS and policy. |

**Validation scope** — The sample manifests were checked against the KubeVirt v1.10.0 and CDI v1.67.0 schemas. Validate conversion and first boot with a nonproduction copy before scheduling a migration.
