# macOS golden image

`thinair mac` boots copy-on-write clones of one installed macOS 14 disk at
`/var/openebs/local/macos-golden/14-xcode` on the `thinair-vm` node. It is not backed up:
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

## Xcode and the iOS simulator

`14-xcode` is the plain install (`14`, kept as a fallback) plus Xcode 16.2, the newest
that runs on macOS 14 Intel. Boot an overlay of `14` with 14 GB RAM, then:

1. `xcodes download 16.2` on a Mac signed in to Apple. Copy the .xip in, `xip -x`, move
   to /Applications, `xcode-select -s`, `xcodebuild -license accept`, `-runFirstLaunch`.
2. `sudo xcodebuild -downloadPlatform iOS` fetches iOS 18.3.1, which 16.2 ignores until
   `xcrun simctl runtime match set iphoneos18.2 22D8075`.
3. Boot the iPhone 16 and iPad Pro 11-inch once each. The first boot migrates data for
   over 4 minutes and macOS scans Xcode for about 15; clones then skip both.
4. Disable `com.apple.ReportCrash` (gui and user) and `com.apple.ReportCrash.Root`
   (system). The default wallpaper needs Metal and crashes every 5 seconds, and
   reporting that took two CPUs.
5. Node from nodejs.org, `sudo npm i -g agent-device`, `/usr/local/bin` in `~/.zshenv`,
   and one `agent-device snapshot` so its test runner is already built.
6. Shut down, then `qemu-img convert` the overlay into the new folder.

## Switching over

Delete the namespace, `chmod 444` the files, point the PV in
`kubernetes/apps/thinair-vm/vms/app/mac.yaml` at the new folder and keep the old one
until a clone of the new one has booted. The path of a PV cannot be edited, so give the
PV and PVC a new name.

Apple licenses macOS for Apple computers only, so this is for home lab use.
