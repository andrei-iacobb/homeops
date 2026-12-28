# macOS golden image

`thinair mac` boots copy-on-write clones of one installed macOS 14 disk at
`/var/openebs/local/macos-golden/14` on the `thinair-vm` node. It is not backed up:
it can be rebuilt from Apple's download in under two hours. An admin does this by
hand; agents cannot, because it needs a hostPath volume.

```bash
kubectl create namespace macos-golden
kubectl label namespace macos-golden pod-security.kubernetes.io/enforce=privileged
kubectl -n macos-golden create configmap macos-golden --from-file=build.sh --from-file=firstboot.sh --from-file=recovery-launch.sh
kubectl apply -f pod.yaml      # empties macos-golden-next, installs with no clicks
kubectl -n macos-golden port-forward pod/macos 5900 2222:22   # watch, then ssh admin@
```

The installer finishes on its own but macOS 14 drops the automatic account step
(dockur/macos#590), so click through Setup Assistant once: no Apple ID, account `admin`
with password `admin`. Then in Terminal run
`sudo launchctl load -w /System/Library/LaunchDaemons/ssh.plist`, and from here:

```bash
ssh -p 2222 admin@127.0.0.1 'bash -s' < prepare.sh
ssh -p 2222 admin@127.0.0.1 'sudo shutdown -h now'
```

If every CPU spins and nothing is written for minutes, it has deadlocked: send
`system_reset` to QEMU's monitor (`/run/shm/monitor.sock`) and the install resumes.

Then delete the namespace, `chmod 444` the files, point the PV path in
`kubernetes/apps/thinair-vm/vms/app/mac.yaml` at the new folder and keep the old one
until a clone of the new one has booted. The path of a PV cannot be edited, so delete
the PV and PVC first and let Flux recreate them.

Apple licenses macOS for Apple computers only, so this is for home lab use.
