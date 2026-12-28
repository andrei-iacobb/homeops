#!/usr/bin/env bash
# Runs beta's T3OS machine as a VM inside the pod, as a plain user with no
# capabilities. passt gives the guest the pod's own address and hands it every
# TCP port (except the ephemeral range 32768-60999), so Services, probes and
# https://<port>-beta.iacob.uk reach the guest as they would reach a pod.
# The monitor and guest agent are unix sockets and the VM's screen is VNC on the
# pod's loopback: the guest cannot reach them (--no-map-gw).
# No dollar-brace variables in here: Flux would substitute them.
set -eu
disk=/disk/beta.raw vars=/disk/efivars.fd run=/run/vm qemu=

stop() {
  [ -n "$qemu" ] || exit 0
  echo "pod is stopping: asking the guest to shut down"
  python3 -I /start/vmctl.py shutdown || true
}
trap stop TERM INT

# One writer. The data move creates /disk/ready once the copy is verified and
# the old machine is off (docs/fleet/t3os-beta.md). Never create a disk here.
until [ -e /disk/ready ] && [ -e "$disk" ]; do
  [ -e $run/waiting ] || echo "no $disk marked /disk/ready yet, waiting"
  touch $run/waiting
  sleep 5 &
  wait $!
done
# The sockets of an earlier run survive a container restart.
rm -f $run/waiting $run/*.sock
[ -e "$vars" ] || cp /usr/share/OVMF/OVMF_VARS_4M.fd "$vars"

# 5900 is left out for the VM's own screen (below).
while :; do
  passt -f -s $run/passt.sock --no-map-gw -t '~5900' || true
  echo "passt exited, starting it again"
  sleep 1
done &
until [ -S $run/passt.sock ]; do sleep 0.2; done

# shellcheck disable=SC2086
qemu-system-x86_64 -nodefaults -no-user-config -name beta \
  -machine q35,accel=kvm,vmport=off,dump-guest-core=off \
  -cpu host -smp "$VM_CPUS" -m "$VM_MEMORY" \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd \
  -drive if=pflash,format=raw,file="$vars" \
  -object iothread,id=io0 -device virtio-scsi-pci,id=scsi0,iothread=io0 \
  -drive "file=$disk,if=none,id=disk0,format=raw,cache=none,aio=native,discard=unmap,detect-zeroes=unmap" \
  -device scsi-hd,drive=disk0,bus=scsi0.0,rotation_rate=1,bootindex=1 \
  -netdev "stream,id=net0,server=off,addr.type=unix,addr.path=$run/passt.sock,reconnect-ms=2000" \
  -device "virtio-net-pci,netdev=net0,mac=$VM_MAC" \
  -device virtio-serial-pci \
  -chardev "socket,id=qga0,path=$run/qga.sock,server=on,wait=off" \
  -device virtserialport,chardev=qga0,name=org.qemu.guest_agent.0 \
  -qmp "unix:$run/qmp.sock,server=on,wait=off" \
  -object rng-random,id=rng0,filename=/dev/urandom -device virtio-rng-pci,rng=rng0 \
  -device VGA -display none -vnc 127.0.0.1:0 -device qemu-xhci -device usb-tablet -device usb-kbd \
   -rtc base=utc -monitor none $VM_EXTRA &
qemu=$!

# `wait` also returns when a signal arrives, so go round until QEMU is gone.
while :; do
  wait $qemu && rc=0 || rc=$?
  kill -0 $qemu 2>/dev/null || break
done
echo "the VM stopped (QEMU exit code $rc)"
exit "$rc"
