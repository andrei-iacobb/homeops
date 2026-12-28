# macOS golden image

Mac, iPhone and iPad claims share the same Intel macOS 14 image. The
`macos-golden-xcode-fleet` local PV and its read-only claim in `thinair-vm`
point to `/var/mnt/fleet/macos-golden/14-xcode` on `home-cluster`. Keep the
plain `14` install alongside it as a fallback. Neither is backed up.

Each cold start copies only the firmware variables and creates two qcow2
overlays on an ephemeral `fleet-disk` claim. Keep the warm pool at zero.
An idle Mac would reserve the entire 15 GiB Mac budget. The 60 GiB storage
request does not enforce a quota. The launcher caps individual file sizes
at 60 GiB, so a full overlay can cause guest I/O errors. Export any work
before deleting the claim.

The nested CPU omits invariant TSC. Keep `-invtsc` and
`vmware-cpuid-freq=on` together. The startup log records the time to SSH
and any watchdog resets. If OpenCore is still waiting after 20 seconds,
the loader checks the disk icon twice, three seconds apart, before sending
Return. A different icon or resolution leaves the 90-second reset in charge.
Check the desktop and simulator separately.

The CLI waits for the Dock. For iOS it runs the bundled
`/Applications/Xcode.app/Contents/Developer/usr/bin/simctl` wrapper, waits
for `bootstatus`, then opens Simulator. This avoids the default SDK lookup
in `xcrun` on first use. Check these paths and both model names when
updating Xcode.

## Rebuilding the image

The legacy installer below is an **admin-only, offline build recipe**.
It installs packages as root. Do not run it on the live node or relax
the pod security policy for the fleet. Use an isolated build environment
with KVM, the `thinair.iacob.uk/vm-host=true` label and an empty staging
PVC named `macos-golden-next` in a dedicated `macos-golden` namespace. Allow room for the installer and an 80 GiB disk.

```bash
kubectl -n macos-golden create configmap macos-golden --from-file=build.sh --from-file=firstboot.sh --from-file=recovery-launch.sh
kubectl create -f pod.yaml     # refuses a nonempty staging volume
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

If every CPU spins without writes for several minutes, check the installer
screen. A deadlock during installation may clear after `system_reset` on
QEMU's monitor (`/run/shm/monitor.sock`).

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

After the guest is shut down, check that the converted qcow2 has no backing
file. Copy the complete image directory into a **new** folder under
`/var/mnt/fleet/macos-golden/` on `home-cluster`. Throttle the transfer
to protect the SSD pool shared with etcd. Compare sizes and SHA-256 sums,
set regular files to mode 0444 and make the directories traversable by UID
1300. Never overwrite a running clone's backing files.

Create a new PV and PVC pair in
`kubernetes/apps/thinair-vm/vms/app/mac.yaml`. Set the path on the new PV,
keep both hostname pins, and update the template's claim name. A local PV's
path is immutable. Keep the old volume definitions and files until a clone
has booted and the simulator is responsive. To roll back, drain new claims
and restore the previous claim reference. Retire the staging volume only
after verifying the copy.

Apple licenses macOS for Apple computers only, so this is for home lab use.
