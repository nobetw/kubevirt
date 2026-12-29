#!/usr/bin/env bash
# Downloads the worked example's pinned release files. Never calls kubectl.
set -euo pipefail
cd "$(dirname "$0")/.."
kv=v1.10.0
cdi=v1.67.0
case "$(uname -s)-$(uname -m)" in
  Darwin-arm64) platform=darwin-arm64 ;;
  Darwin-x86_64) platform=darwin-amd64 ;;
  Linux-x86_64) platform=linux-amd64 ;;
  Linux-aarch64|Linux-arm64) platform=linux-arm64 ;;
  *) echo "Use the KubeVirt release page to select a client for this workstation." >&2; exit 1 ;;
esac
# SHA-256 values from the corresponding GitHub release asset metadata.
case "$platform" in
  darwin-arm64) digest=1b740833a3c688843e21cd6edf29c7a31bb67b15848bc55b35e3d70fbb12a2f7 ;;
  darwin-amd64) digest=d3922c0cee0e00a1c72321671316978feafa7db705fa808a6d555664fd0f0715 ;;
  linux-amd64)  digest=a46a344917e7131c5bdebcc186804b16127b9b6606525e39beacfbb9e326e737 ;;
  linux-arm64)  digest=4295a93ec83fef3a236fdc2e2aa2bd45eebafc43070411f370678a21399984a5 ;;
esac
if command -v shasum >/dev/null; then
  checksum=(shasum -a 256)
elif command -v sha256sum >/dev/null; then
  checksum=(sha256sum)
else
  echo "Install shasum or sha256sum first." >&2
  exit 1
fi
mkdir -p tools
stage=$(mktemp -d tools/.download.XXXXXXXX)
trap 'rm -rf "$stage"' EXIT

fetch_verified_asset() {
  local url="$1" name="$2" sha="$3" result
  printf 'Downloading %s\n' "${url##*/}"
  curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 -o "$stage/$name" "$url"
  result=$("${checksum[@]}" "$stage/$name")
  if [[ "${result%% *}" != "$sha" ]]; then
    echo "SHA-256 mismatch for $name. Stopping before installation." >&2
    exit 1
  fi
}

base=https://github.com/kubevirt
virt="$base/kubevirt/releases/download/$kv"
storage="$base/containerized-data-importer/releases/download/$cdi"
fetch_verified_asset "$virt/virtctl-$kv-$platform" virtctl "$digest"
fetch_verified_asset "$virt/kubevirt-operator.yaml" kubevirt-operator.yaml \
  ad36ebf8aab206c538e1746e9ac295cb7ac473489dc27b99a6225a17915e9bf2
fetch_verified_asset "$virt/kubevirt-cr.yaml" kubevirt-cr.yaml \
  43106136dbce3312bdbfdeae612aacafc6c12da518d233f90645b4685d84a2af
fetch_verified_asset "$storage/cdi-operator.yaml" cdi-operator.yaml \
  9f21aa1a6fca9fa4f4aa57f41e5c762f039bd65645206fbc20f691ff23ae8703
fetch_verified_asset "$storage/cdi-cr.yaml" cdi-cr.yaml \
  a497f90de608c1df26f9ee4095289373f17132d74a2042ca03e00c17c964f8a7
chmod 0755 "$stage/virtctl"
mv "$stage"/* tools/
printf 'Verified virtctl %s for %s and manifests for KubeVirt %s and CDI %s in ./tools/\n' "$kv" "$platform" "$kv" "$cdi"
