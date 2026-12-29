# beta on T3OS

Beta runs on [T3OS](https://github.com/pingdotgg/t3os) as a test (since 2026-12-28).
alpha is a plain pod, gamma is a Kata pod.

- It is a VM inside the pod `beta-vm-0` (namespace `code`, node home-cluster): QEMU on
  `/dev/kvm`, UEFI, 8 cores, 16 GB. The pod runs as a plain user with no capabilities.
  `kubernetes/apps/code/beta/app/vm.yaml` and `vm-start.sh` define it.
- The whole machine is one file, `beta.raw` (250 GB, sparse), on the claim
  `beta-vm-disk` on the fleet disk. The UEFI variables sit beside it in `efivars.fd`.
- `https://beta.iacob.uk`, `https://beta-desktop.iacob.uk` (noVNC, asks for the VNC
  password in `~/.config/t3os/vncpasswd`) and `https://<port>-beta.iacob.uk` work as
  for the other workers. The guest has the pod's address, and every TCP port goes to
  it except 5900 and 32768-60999.
- It is the same T3 environment as the old pod: same ID, threads and projects.
- Admin access: `ssh t3@192.168.1.202` with Andrei's key (Service `beta-ssh`). `sudo`
  needs no password. If that address does not answer:
  `kubectl -n code port-forward beta-vm-0 2222:22`, then
  `ssh -p 2222 -o HostKeyAlias=192.168.1.202 t3@127.0.0.1`.
- Backup: CronJob `beta-vm-backup` in `code`, nightly at 04:35, restic repo `beta-vm`.

## Stop, start, look at it

- Restart: `kubectl -n code delete pod beta-vm-0`. Stop: `kubectl -n code scale
  statefulset beta-vm --replicas=0`. Both shut the guest down cleanly first, through
  the QEMU guest agent, because T3OS ignores the power button.
- `sudo reboot` inside works as usual. After `sudo poweroff` the pod starts it again.
- The VM's own screen, for a boot that hangs: `kubectl -n code port-forward beta-vm-0
  5900`, then point a VNC viewer at `127.0.0.1:5900`. It has no password and is only
  reachable this way.
- To boot from a CD (rescue or reinstall; not tried in the pod yet), copy the ISO onto
  the volume and set
  `VM_EXTRA` in `vm.yaml` to
  `-drive file=/disk/rescue.iso,if=none,id=cd,format=raw,readonly=on -device scsi-cd,drive=cd,bus=scsi0.0,bootindex=0`.
- The pod only boots `beta.raw` when a file `ready` lies beside it. Without it the
  pod waits and says so in its log. Remove `ready` before anything else writes to the
  disk.

## The disk is kept

Deleting the pod, the StatefulSet or even the claim does not delete the disk: the
volume has reclaim policy Retain and Flux never prunes the claim. After a deleted
claim the volume shows as `Released`. To attach it again:

    kubectl get pv | grep beta-vm-disk
    kubectl patch pv <name> --type json -p '[{"op":"remove","path":"/spec/claimRef"}]'

then add `volumeName: <name>` to the claim in `vm-disk.yaml`. To really delete the
disk, delete `beta.raw` from inside the import pod, then the claim and the volume.

The file can grow to 250 GB on a 300 GB disk shared with the throwaway devices, and
nothing enforces a limit. Space freed in the guest comes back with the weekly
`fstrim` there.

## Moving the disk

`docs/fleet/beta-vm/disk-copy.py` copies a disk into the volume over one TCP
connection, skips empty space, and can send just the blocks that changed since an
earlier copy. `import-pod.yaml` in the same folder is a shell on the volume. This is
how the machine came off Proxmox VM 102:

    # on the Proxmox host; Z is the VM's 250G zvol
    zfs snapshot $Z@move1 && zfs set snapdev=visible $Z
    python3 disk-copy.py send /dev/zvol/$Z@move1 --listen 9000
    # in the import pod, the line that `send` printed
    python3 -I /tmp/disk-copy.py recv /disk/beta.raw --from 192.168.1.100:9000 --token ...
    python3 -I /tmp/disk-copy.py sum /disk/beta.raw     # must equal what `send` printed
    # later, with the VM shut down
    zfs snapshot $Z@move2
    python3 disk-copy.py send /dev/zvol/$Z@move2 --base /dev/zvol/$Z@move1 --listen 9000
    # in the import pod: recv again, sum again. Only if both sums are equal:
    touch /disk/ready

Only one writer at a time: before starting the import pod on a disk that is in use,
scale `beta-vm` to 0 and wait until `beta-vm-0` is gone. The same tool moves the disk
the other way. Going back to an older copy loses the work done since.

If `recv` ever says FAILED, delete `beta.raw` and start from the full copy.

## Inside the guest

Two things differ from a stock T3OS install, both in `/etc`:

- `beta-firewall.service` loads `/etc/nftables-beta.nft`, which keeps port 6080 for
  the cluster: `ip saddr != { 192.168.1.85, 10.67.0.0/16 }` is rejected. The
  CiliumNetworkPolicy `beta-vm-desktop` then narrows it to Envoy.
- The backup's SSH key in `~t3/.ssh/authorized_keys` can only run one `tar` command.

## Rebuild

Steps 2 and 3 are how it should go in the pod; they have not been run yet.

1. Unpack the T3OS release and write `~/.config/t3os/build.env` (`T3OS_USER=t3`,
   `T3OS_HOSTNAME=t3os-beta`, `SSH_KEYS_FILE`), then run `stick/build.sh`.
2. Scale `beta-vm` to 0 and start the import pod. Copy the ISO to `/disk/rescue.iso`,
   move the old `beta.raw` and `efivars.fd` away, create an empty disk with
   `truncate -s 250G /disk/beta.raw`, and `touch /disk/ready`.
3. Set `VM_EXTRA` as above with `bootindex=2` (disk first, then CD) and scale to 1.
   It installs without input in about 8 minutes and restarts itself once more during
   first boot. Remove `VM_EXTRA` and delete the ISO after: it holds the VM's SSH host
   key.
4. Run `stick/desktop.sh`, restore `/home/t3` from the backup, and redo the two
   changes under "Inside the guest".

## Back to the pod

The old pod and its volumes were removed on 2026-12-29. To go back, revert that pull
request for an empty pod, copy the VM's `/home/t3` into it, then point the routes at it.
The old volumes' last restic snapshots (29 Dec, `beta` and `beta-workspace`) are still
in the backup bucket.
