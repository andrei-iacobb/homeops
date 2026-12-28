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

## thinair-vm (192.168.1.86)

Worker for throwaway VMs (Proxmox VM 110 on DL360G9), added 27 Dec 2026. It is not in
`talconfig.yaml`: `talhelper genconfig` fails on Talos 1.14, and its machine config
holds cluster secrets, so it lives outside git at
`talos/clusterconfig/kubernetes-thinair-vm.yaml` on Andrei's Mac. The node registers
with the label `thinair.iacob.uk/vm-host=true` and a NoSchedule taint of the same key.
Same schematic as home-cluster (Kata, qemu-guest-agent). Nothing on it needs a backup. The Proxmox VM
needs `args: -cpu host,+kvm_pv_eoi,+kvm_pv_unhalt,+invtsc`: macOS guests want a stable
clock.
