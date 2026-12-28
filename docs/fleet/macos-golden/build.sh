#!/usr/bin/env bash
# dockur/macos's Dockerfile, run in the pod: its last release (3.12) predates the unattended installer.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq; apt-get --no-install-recommends -y -qq install xar cpio gzip mtools libbz2-1.0 xmlstarlet spirv-tools vulkan-tools >/dev/null
OC=1.0.7; KVMOC=0.7; HIDE=2.0.0; OSX=326053dd61f49375d5dfb28ee715d38b04b5cd8e
get() { wget -q --timeout=30 --tries=5 "$1" -O "$2"; }
for b in RELEASE DEBUG; do f=${b,,}
  get "https://github.com/acidanthera/OpenCorePkg/releases/download/$OC/OpenCore-$OC-$b.zip" /tmp/oc-$f.zip
  unzip -q /tmp/oc-$f.zip 'X64/EFI/*' -d /tmp/oc-$f; mkdir -p /opencore/$f; cp -a /tmp/oc-$f/X64/EFI /opencore/$f/EFI; done
unzip -p /tmp/oc-release.zip Utilities/macserial/macserial.linux > /usr/local/bin/macserial; chmod 755 /usr/local/bin/macserial
echo $OC > /opencore/version; echo git-16a5b47 > /etc/version
get https://github.com/dockur/macos/archive/16a5b470.tar.gz /tmp/src.tgz
mkdir /tmp/src && tar xzf /tmp/src.tgz -C /tmp/src --strip-components=1
cp -a /tmp/src/src/. /run/; mkdir -p /assets; cp -a /tmp/src/assets/. /assets/
cp /src/firstboot.sh /run/install/firstboot/launch.sh # adds SSH, stops sleep
cp /src/recovery-launch.sh /run/install/recovery/launch.sh # upstream's, with its two Sonoma bugs fixed
chmod -R a+rx /run/*.sh /run/install
cp /qm/usr/bin/qemu-system-x86_64 /usr/bin/; cp /qm/usr/share/qemu/reims-vgpu-gop.rom /usr/share/qemu/
get https://github.com/qemus/qemu-macos/releases/latest/download/air-dis /usr/local/bin/air-dis; chmod 755 /usr/local/bin/air-dis
mkdir -p /usr/share/OVMF; for f in OVMF_CODE OVMF_VARS OVMF_VARS-1024x768 OVMF_VARS-1920x1080; do get https://raw.githubusercontent.com/kholia/OSX-KVM/$OSX/$f.fd /usr/share/OVMF/$f.fd; done
get https://github.com/Carnations-Botanica/VMHide/releases/download/$HIDE/VMHide-$HIDE-RELEASE.zip /vmh.zip
get https://github.com/LongQT-sea/OpenCore-ISO/releases/download/v$KVMOC/LongQT-OpenCore-v$KVMOC.iso /opencore.iso
rm -rf /tmp/oc-*; echo "BUILD DONE"
exec /usr/bin/tini -s /run/entry.sh
