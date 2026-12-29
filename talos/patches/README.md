# Talos Patching

This directory contains Kustomization patches that are added to the talhelper configuration file.

<https://www.talos.dev/v1.7/talos-guides/configuration/patching/>

## Patch Directories

Under this `patches` directory, there are several sub-directories that can contain patches that are added to the talhelper configuration file.
Each directory is optional and therefore might not created by default.

- `global/`: patches that are applied to both the controller and worker configurations
- `controller/`: patches that are applied to the controller configurations
- `worker/`: patches that are applied to the worker configurations
- `${node-hostname}/`: patches that are applied to the node with the specified name

## The fleet disk

home-cluster (Proxmox VM 106) has a second 300 GB disk, `virtio1`, added live on 28 Dec
2026 for the coding fleet: beta, emulators, Macs and dev servers. Talos mounts it at
`/var/mnt/fleet`; StorageClass `fleet-disk` puts volumes on it. It was applied with
`talosctl patch mc --mode=no-reboot` because `talhelper genconfig` fails on Talos 1.14:

```yaml
apiVersion: v1alpha1
kind: UserVolumeConfig
name: fleet
provisioning:
  diskSelector:
    match: disk.dev_path == "/dev/vdb" && !system_disk
  minSize: 250GiB
filesystem:
  type: xfs
```

It is on the same SSDs as the system disk, so its speed is capped in Proxmox
(`mbps_wr=40,mbps_rd=150`, bursts 80/300, `iops_wr=1200,iops_rd=4000`). Keep the cap: an
uncapped 57 GB copy starved etcd and took the API and every internal address down for
five minutes. At 80 MB/s one etcd write already stalled for 14 s
(tested 2026-12-29), so do not raise it on these SSDs. If the kubelet then logs `context deadline exceeded` for
`kube-apiserver-home-cluster` for minutes, `talosctl service kubelet restart` clears it
without stopping any pod.
