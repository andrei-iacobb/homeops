# beta on T3OS

Beta runs on [T3OS](https://github.com/pingdotgg/t3os) as a test (since 2026-12-28).
alpha is a plain pod, gamma is a Kata pod.

- Proxmox VM 102 `t3os-beta` on DL360: 16 cores capped at 12, 24 GB, 250 GB disk,
  MAC `BC:24:11:5D:67:FD`, which DHCP gives 192.168.1.202.
- `https://beta.iacob.uk` and `https://<port>-beta.iacob.uk` reach it through
  `kubernetes/apps/code/beta/app/vm.yaml` and `code/devports/app/workers.yaml`.
- `https://beta-desktop.iacob.uk` shows the agents' screen (noVNC, port 6080, open to
  the cluster node only). It asks for the VNC password, in `~/.config/t3os/vncpasswd`.
- It is the same T3 environment as the old pod: same ID, threads and projects.
- Admin access: `ssh t3@192.168.1.202` with Andrei's key. `sudo` needs no password.
- Backup: CronJob `beta-vm-backup` in `code`, nightly at 04:35, restic repo `beta-vm`.

## Rebuild

1. Unpack the T3OS release and write `~/.config/t3os/build.env` (`T3OS_USER=t3`,
   `T3OS_HOSTNAME=t3os-beta`, `SSH_KEYS_FILE`), then run `stick/build.sh`.
2. Upload the ISO to DL360 and create the VM with the settings above, UEFI, no
   pre-enrolled keys, boot order disk then CD. It installs without input in about 8
   minutes and restarts itself once more during first boot. Delete the ISO after: it
   holds the VM's SSH host key.
3. Run `stick/desktop.sh`, then restore `/home/t3` from the backup.

## Back to the pod

The old pod is parked at 0 replicas with its volumes as they were at the switch. Copy
the VM's `/home/t3` over them, then revert the pull request that added this file.
