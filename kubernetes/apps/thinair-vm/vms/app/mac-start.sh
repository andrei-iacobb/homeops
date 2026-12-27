#!/usr/bin/env bash
# Boots a throwaway clone of the macOS golden image as a plain user.
# /golden is read-only; every write goes to an overlay that dies with the pod.
# SSH is 127.0.0.1:2222 (kubectl port-forward reaches it), the live screen is
# noVNC on :8006.
set -eu
cd /data
mkdir -p nginx
qemu-img create -q -f qcow2 -b /golden/data.qcow2 -F qcow2 disk.qcow2
qemu-img create -q -f qcow2 -b /golden/boot.img -F raw boot.qcow2
cp /golden/macos.vars vars.fd
chmod 600 vars.fd
cat >nginx.conf <<'NGINX'
pid /data/nginx/pid;
error_log stderr warn;
events {}
http {
  include /etc/nginx/mime.types;
  access_log off;
  client_body_temp_path /data/nginx/b;
  proxy_temp_path /data/nginx/p;
  fastcgi_temp_path /data/nginx/f;
  uwsgi_temp_path /data/nginx/u;
  scgi_temp_path /data/nginx/s;
  server {
    listen 8006;
    absolute_redirect off;
    root /usr/share/novnc;
    location = / { return 302 /vnc.html?autoconnect=1&resize=scale; }
    location /websockify {
      proxy_pass http://127.0.0.1:5700;
      proxy_http_version 1.1;
      proxy_set_header Upgrade $http_upgrade;
      proxy_set_header Connection upgrade;
      proxy_buffering off;
      proxy_read_timeout 1h;
      proxy_send_timeout 1h;
    }
  }
}
NGINX
nginx -c /data/nginx.conf
drive="cache=unsafe,aio=threads,discard=unmap,detect-zeroes=on,if=none,format=qcow2"
# The same machine the golden image was installed on, minus the installer.
exec /qemu/usr/bin/qemu-system-x86_64 -L /usr/share/qemu -nodefaults -name mac \
  -machine q35,smm=off,graphics=off,vmport=off,dump-guest-core=off,hpet=off,accel=kvm \
  -global kvm-pit.lost_tick_policy=discard \
  -cpu Skylake-Client-v4,kvm=on,l3-cache=on,+hypervisor,-invtsc,vendor=GenuineIntel,vmx=off,vmware-cpuid-freq=on,-pdpe1gb \
  -smp 6,sockets=3,dies=1,cores=2,threads=1 -m 8G \
  -display vnc=127.0.0.1:0,websocket=5700 -device vmware-svga -monitor none -serial stdio \
  -device nec-usb-xhci,id=xhci -global nec-usb-xhci.msi=off -device usb-kbd,bus=xhci.0 -device usb-tablet \
  -netdev user,id=net0,ipv6=off,hostname=mac,hostfwd=tcp:127.0.0.1:2222-:22 \
  -device "virtio-net-pci,netdev=net0,romfile=,mac=$(cat /golden/macos.mac)" -uuid "$(cat /golden/macos.id)" \
  -object iothread,id=io0 \
  -drive "file=/data/disk.qcow2,id=disk,$drive" -device virtio-blk-pci,drive=disk,bus=pcie.0,addr=0xa,iothread=io0,bootindex=3 \
  -drive "file=/data/boot.qcow2,id=boot,$drive" -device virtio-blk-pci,drive=boot,bus=pcie.0,addr=0x5,iothread=io0,bootindex=9 \
  -rtc base=utc -smbios type=2 \
  -global ICH9-LPC.disable_s3=1 -global ICH9-LPC.disable_s4=1 -global ICH9-LPC.acpi-pci-hotplug-with-bridge-support=off \
  -device "isa-applesmc,osk=ourhardworkbythesewordsguardedpleasedontsteal(c)AppleComputerInc" \
  -drive if=pflash,format=raw,readonly=on,file=/golden/macos.rom -drive if=pflash,format=raw,file=/data/vars.fd \
  -object rng-random,id=rng0,filename=/dev/urandom -device virtio-rng-pci,rng=rng0,bus=pcie.0 \
  -fw_cfg name=opt/org.tianocore/UninstallMemAttrProtocol,string=y
