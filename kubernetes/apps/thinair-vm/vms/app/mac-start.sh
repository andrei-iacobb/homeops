#!/usr/bin/env bash
# Boots a throwaway clone of the macOS golden image as a plain user.
# /golden is read-only; every write goes to an overlay that dies with the pod.
# SSH is 127.0.0.1:2222 (kubectl port-forward reaches it), the live screen is
# noVNC on :8006.
set -eu
cd /data
if [[ ! -w . ]]; then
  echo "Mac overlay volume /data is not writable" >&2
  exit 1
fi
for f in data.qcow2 boot.img macos.vars macos.rom macos.id macos.mac; do
  if [[ ! -r /golden/$f || ! -s /golden/$f ]]; then
    echo "Missing or unreadable Mac image file: /golden/$f" >&2
    exit 1
  fi
done
mkdir -p nginx
# fleet-disk is hostpath-backed. Bound the main overlay even when the
# storage provisioner ignores its 60 GiB request (bash uses KiB).
ulimit -f $((60 * 1024 * 1024))
qemu-img create -q -f qcow2 -o lazy_refcounts=on -b /golden/data.qcow2 -F qcow2 disk.qcow2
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
    location = / { return 302 /vnc.html; }
    location = /shot.png { proxy_pass http://127.0.0.1:8007; }
    location /websockify {
      proxy_pass http://127.0.0.1:5700/;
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
# GET /shot.png is the VM's display: macOS hides windows from screencapture over SSH.
# It also resets a boot that hangs (the boot loader does, about one time in ten).
cat >helper.py <<'PY'
import http.server, json, socket, threading, time, zlib

def qmp(command, **arguments):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect("/data/qmp.sock")
        f = s.makefile("rw")
        f.readline()
        for cmd in ({"execute": "qmp_capabilities"}, {"execute": command, "arguments": arguments}):
            f.write(json.dumps(cmd) + "\n")
            f.flush()
            while "return" not in (reply := json.loads(f.readline())):
                if "error" in reply:
                    raise RuntimeError(reply["error"]["desc"])

def ssh_up():
    try:
        with socket.create_connection(("127.0.0.1", 2222), 5) as s:
            return s.recv(4) == b"SSH-"
    except OSError:
        return False

def at_picker():
    # Match only the disk icon in this image's OpenCore picker. Any change
    # in theme or resolution leaves recovery to the normal reset timer.
    qmp("screendump", filename="/data/picker.ppm", format="ppm")
    with open("/data/picker.ppm", "rb") as f:
        if f.read(17) != b"P6\n1920 1080\n255\n":
            return False
        rgb = f.read()
    icon = b"".join(rgb[(y*1920+912)*3:(y*1920+1008)*3] for y in range(470, 580))
    return zlib.crc32(icon) == 0xce024de5

def watch_boot():
    start = attempt = time.monotonic()
    resets = 0
    checked = False
    while not ssh_up():
        elapsed = time.monotonic() - attempt
        try:
            if elapsed > 90:
                attempt = time.monotonic()
                checked = False
                qmp("system_reset")
                resets += 1
                print(f"Mac has no SSH after 90s, reset {resets}", flush=True)
            elif elapsed > 20 and not checked:
                checked = True
                if at_picker():
                    time.sleep(3)
                    if at_picker():
                        qmp("send-key", keys=[{"type": "qcode", "data": "ret"}])
                        print("Mac OpenCore picker stalled, selected default disk", flush=True)
        except (OSError, RuntimeError, ValueError) as e:
            print("Mac boot monitor:", e, flush=True)
        time.sleep(2)
    print(f"Mac SSH ready in {time.monotonic()-start:.0f}s after {resets} resets", flush=True)

class Shot(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            qmp("screendump", filename="/data/shot.png", format="png")
        except (OSError, RuntimeError, ValueError) as e:
            return self.send_error(500, str(e))
        with open("/data/shot.png", "rb") as png:
            body = png.read()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

threading.Thread(target=watch_boot, daemon=True).start()
http.server.HTTPServer(("127.0.0.1", 8007), Shot).serve_forever()
PY
python3 -I helper.py &
drive="cache=unsafe,aio=threads,discard=unmap,detect-zeroes=unmap,if=none,format=qcow2"
# Hide TSX and pass the clock frequency via CPUID. The nested host does
# not expose invariant TSC.
cpu="Skylake-Client,-hle,-rtm,kvm=on,vendor=GenuineIntel,-invtsc,vmware-cpuid-freq=on"
cpu+=",+ssse3,+sse4.2,+popcnt,+avx,+aes,+xsave,+xsaveopt,+pcid,+invpcid,+tsc-deadline,+rdtscp"
# The same machine the golden image was installed on, minus the installer.
exec /qemu/usr/bin/qemu-system-x86_64 -L /usr/share/qemu -nodefaults -name mac \
  -machine q35,smm=off,graphics=off,vmport=off,dump-guest-core=off,hpet=off,accel=kvm \
  -global kvm-pit.lost_tick_policy=discard \
  -cpu "$cpu" -smp 6,sockets=1,cores=3,threads=2 -m 14G \
  -display vnc=127.0.0.1:0,websocket=5700 -device vmware-svga -monitor none -serial stdio \
  -qmp unix:/data/qmp.sock,server=on,wait=off \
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
